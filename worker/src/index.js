// adbuddy on Cloudflare: one container running the FastAPI app in ../,
// asleep when idle. Cloudflare Access guards the hostname and the app verifies
// the Access token itself, so this Worker only forwards requests.
//
// The app keeps jobs and finished ads in memory, so every request goes to one
// named instance, and an unsaved ad is gone once the container stops (30 idle
// minutes, or a deploy). The friends' daily limit has to outlive that, so it is
// counted in this Durable Object's storage; the app calls http://quota.internal.
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";

const INSTANCE = "main";
const IDLE_MS = 30 * 60 * 1000;
const APP_VARS = [
  "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GOOGLE_DRIVE_API_KEY",
  "CF_ACCESS_AUD", "ADMIN_EMAILS", "FRIEND_DAILY_LIMIT", "COMMIT",
  "CONTACT_EMAIL", "CF_ACCESS_TEAM_DOMAIN", // optional; the app has defaults
];

export class AdBuddy extends DurableObject {
  ready = null; // shared by concurrent requests while the container starts

  constructor(ctx, env) {
    super(ctx, env);
    // The idle timeout is lost when this object restarts; the container is not.
    if (ctx.container.running) {
      ctx.blockConcurrencyWhile(() => ctx.container.setInactivityTimeout(IDLE_MS));
    }
  }

  async fetch(request) {
    this.ready ??= this.ensureReady().finally(() => { this.ready = null; });
    await this.ready;
    const url = new URL(request.url);
    url.protocol = "http:"; // the container speaks plain HTTP
    return this.ctx.container.getTcpPort(8080).fetch(new Request(url, request));
  }

  async ensureReady() {
    const c = this.ctx.container;
    const version = this.env.VERSION.id;
    if (c.running) {
      // A deploy or a changed secret makes a new version: replace the container.
      const info = await c.inspect();
      if (info && info.labels.version !== version) await c.destroy();
    }
    if (!c.running) {
      await this.quotaReleasePending(); // jobs that died with the last container
      const env = { QUOTA_URL: "http://quota.internal" };
      for (const k of APP_VARS) if (this.env[k]) env[k] = this.env[k];
      await c.interceptOutboundHttp("quota.internal", this.ctx.exports.Quota);
      c.start({
        image: c.images.app,
        // Four 12 MP photos at once peak near 520 MB; 3 GiB is the least 1 vCPU allows.
        instance: { vcpu: 1, memoryMib: 3072, diskMb: 4000 },
        enableInternet: true,
        env,
        labels: { version },
      });
      console.log(`container starting: commit ${this.env.COMMIT}, version ${version}`);
      c.monitor().catch((e) => console.error("container stopped", e));
      await c.setInactivityTimeout(IDLE_MS);
    }
    let last;
    for (let i = 0; i < 150; i++) {
      try {
        const r = await c.getTcpPort(8080).fetch("http://container/healthz", {
          signal: AbortSignal.timeout(2000),
        });
        await r.body?.cancel();
        if (r.ok) return;
        last = new Error(`healthz ${r.status}`);
      } catch (e) {
        last = e;
      }
      await scheduler.wait(200);
    }
    throw new Error("container did not become ready", { cause: last });
  }

  // Daily limit: one key per (day, email); older days are dropped as we go.
  async quotaUsed(email, day) {
    return (await this.ctx.storage.get(`quota:${day}:${email}`)) ?? 0;
  }

  async quotaConsume(email, day, limit, charge) {
    const old = await this.ctx.storage.list({ start: "quota:", end: `quota:${day}:`, limit: 128 });
    if (old.size) await this.ctx.storage.delete([...old.keys()]);
    const used = await this.quotaUsed(email, day);
    if (used >= limit) return false;
    await this.ctx.storage.put({
      [`quota:${day}:${email}`]: used + 1,
      [`pending:${charge}`]: `quota:${day}:${email}`,
    });
    return true;
  }

  async quotaSettle(charge) {
    await this.ctx.storage.delete(`pending:${charge}`);
  }

  // Does nothing for a charge already settled or refunded, so it can be retried.
  async quotaRefund(charge) {
    const key = await this.ctx.storage.get(`pending:${charge}`);
    if (!key) return;
    await this.ctx.storage.delete(`pending:${charge}`);
    const used = (await this.ctx.storage.get(key)) ?? 0;
    if (used > 0) await this.ctx.storage.put(key, used - 1);
  }

  // Who published which ad, so friends can take down their own.
  async setOwner(slug, email) {
    await this.ctx.storage.put(`owner:${slug}`, email);
  }

  async ownedBy(email) {
    const all = await this.ctx.storage.list({ prefix: "owner:" });
    return [...all].filter(([, e]) => e === email).map(([k]) => k.slice("owner:".length));
  }

  async quotaReleasePending() {
    for (const k of (await this.ctx.storage.list({ prefix: "pending:" })).keys()) {
      await this.quotaRefund(k.slice("pending:".length));
    }
  }
}

// Reached only from inside the container, as http://quota.internal/<op>.
export class Quota extends WorkerEntrypoint {
  async fetch(request) {
    const { email, day, limit, charge, slug } = await request.json();
    const store = this.env.ADBUDDY.getByName(INSTANCE);
    switch (new URL(request.url).pathname) {
      case "/used": return Response.json({ used: await store.quotaUsed(email, day) });
      case "/consume": return Response.json({ ok: await store.quotaConsume(email, day, limit, charge) });
      case "/settle": await store.quotaSettle(charge); return Response.json({ ok: true });
      case "/refund": await store.quotaRefund(charge); return Response.json({ ok: true });
      case "/own": await store.setOwner(slug, email); return Response.json({ ok: true });
      case "/owned": return Response.json({ slugs: await store.ownedBy(email) });
      default: return new Response("not found", { status: 404 });
    }
  }
}

export default {
  fetch(request, env) {
    return env.ADBUDDY.getByName(INSTANCE).fetch(request);
  },
};
