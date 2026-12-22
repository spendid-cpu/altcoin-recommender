// GitHub 예약 실행(schedule)이 하루 몇 번만 들어오는 문제(2026-12-18~) 때문에 만든 외부 시계.
// 5분마다 깨어나 GitHub Actions의 최근 실행을 보고, 필요한 작업만 workflow_dispatch로 실행시킨다.
//
// 주의: scan·track·stock은 같은 동시 실행 그룹(state-db)을 쓴다. GitHub은 그룹당 '대기' 1개만
// 두고, 새 대기가 오면 이전 대기를 취소한다. 그래서 이 그룹에 대기 중인 실행이 있으면 아무것도 보내지
// 않는다(스캔 대기가 추적 대기에 밀려 취소되는 것을 막는다).
// GitHub 자체 예약도 그대로 남겨 둔다 — 둘 다 들어와도 위 규칙 때문에 겹쳐 쌓이지 않는다.

const STATE_WRITERS = ["scan", "track", "stock"];
const SCAN_EVERY_MIN = 15;
const TRACK_EVERY_MIN = 5;
const WATCHDOG_EVERY_MIN = 30;
// 이보다 오래 시작을 못 한 실행은 '굳은 실행'으로 보고 없는 셈 친다. 2026-12-20에 취소도 안 되는 waiting 실행 하나를
// 계속 '대기 중'으로 세는 바람에 이 시계가 38시간 동안 스캔·추적을 한 번도 안 보냈다.
const STUCK_MIN = 20;

async function gh(env, path, init = {}) {
  const res = await fetch(`https://api.github.com/repos/${env.REPO}${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "altcoin-dispatcher",
      ...(init.headers || {}),
    },
  });
  if (!res.ok && res.status !== 204) {
    throw new Error(`${init.method || "GET"} ${path} -> ${res.status} ${await res.text()}`);
  }
  return res.status === 204 ? null : res.json();
}

function minutesSince(iso, now) {
  return iso ? (now - Date.parse(iso)) / 60000 : Infinity;
}

async function dispatch(env, workflow) {
  await gh(env, `/actions/workflows/${workflow}.yml/dispatches`, {
    method: "POST",
    body: JSON.stringify({ ref: env.BRANCH || "master" }),
  });
}

export async function tick(env, now = Date.now()) {
  const data = await gh(env, "/actions/runs?per_page=50");
  const runs = data.workflow_runs || [];
  const latest = {};
  // 최신순으로 온다. 취소된 실행은 실제로 돈 게 아니므로 '최근 실행'으로 치지 않는다.
  for (const r of runs) if (!latest[r.name] && r.conclusion !== "cancelled") latest[r.name] = r;
  const active = (r) => r && ["queued", "waiting", "pending", "requested", "in_progress"].includes(r.status);
  const queued = runs.some((r) => STATE_WRITERS.includes(r.name) && ["queued", "waiting", "pending", "requested"].includes(r.status)
    && minutesSince(r.created_at, now) < STUCK_MIN);

  const sent = [];
  if (!queued) {
    const scanAge = minutesSince(latest.scan?.created_at, now);
    const trackAge = minutesSince(latest.track?.created_at, now);
    // 스캔이 밀렸으면 스캔 우선(스캔 한 번이 추천·후보를 갱신한다), 아니면 추적.
    if (scanAge >= SCAN_EVERY_MIN - 1) {
      await dispatch(env, "scan");
      sent.push("scan");
    } else if (trackAge >= TRACK_EVERY_MIN - 1) {
      await dispatch(env, "track");
      sent.push("track");
    }
  }
  const wd = latest.watchdog;
  if (!(active(wd) && minutesSince(wd.created_at, now) < STUCK_MIN) && minutesSince(wd?.created_at, now) >= WATCHDOG_EVERY_MIN - 1) {
    await dispatch(env, "watchdog");
    sent.push("watchdog");
  }
  return { queued, sent };
}

export default {
  async scheduled(event, env, ctx) {
    const result = await tick(env, event.scheduledTime);
    console.log(JSON.stringify(result));
  },
  // 상태 확인용(실행은 하지 않음): 배포 후 주소를 열면 최근 실행 요약을 보여 준다.
  async fetch(request, env) {
    const data = await gh(env, "/actions/runs?per_page=10");
    const rows = (data.workflow_runs || []).map((r) => `${r.created_at} ${r.name} ${r.event} ${r.status} ${r.conclusion || ""}`);
    return new Response(rows.join("\n") + "\n", { headers: { "content-type": "text/plain; charset=utf-8" } });
  },
};
