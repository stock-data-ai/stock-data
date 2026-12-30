interface Env {
  GH_TOKEN: string;
  /** 平日晚上「資料到齊沒」的探測用（wrangler secret put FINMIND_API_TOKEN）。沒設就退回固定時間。 */
  FINMIND_API_TOKEN?: string;
  AWS_SES_ACCESS_KEY_ID: string;
  AWS_SES_SECRET_ACCESS_KEY: string;
  AWS_SES_REGION: string;
}

// Cloudflare day-of-week: 1=Sun 2=Mon 3=Tue 4=Wed 5=Thu 6=Fri 7=Sat
// Ranges (e.g. 1-5) are NOT supported — use comma-separated values only

const REPO = 'stock-data-ai/stock-data';

interface CronJob {
  workflow: string;
  inputs?: Record<string, string>;
  /**
   * 週更任務的備援班：本週（台灣週六 00:00 起）這支 workflow 已有成功或仍在跑的 run 就不 dispatch。
   * 判斷只打一次 GitHub API，不啟動 Actions、不花分鐘數——重試的等待交給這裡，不在 Actions 裡空等。
   */
  skipIfWeekSucceeded?: boolean;
  /** 只在台灣日期的這幾號 dispatch（月營收這類月頻工作），其他天不開 Actions。 */
  monthDays?: number[];
  /**
   * **台股休市日（週末、國定假日、颱風假）不派**——上游沒有新資料，跑了只是空轉。判斷只走 `isTwClosedToday`
   * （日曆 src/data/market/tw-trading-calendar.json，由 finance_tools/core/trading_day.py 維護）。
   * health-check.yml 同一班要標 `tw_trading_day_only`，否則休市日會被判成漏跑（check-cron-consistency 擋）。
   */
  twTradingDayOnly?: boolean;
}

const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => from + i);

const CRON_MAP: Record<string, CronJob> = {
  '0 0 * * 7':            { workflow: 'etf-holdings-update.yml' },                                  // 台灣 08:00 週六（ETF 週更：骨架、配息、基本資料；2026-12-11 起不抓 CMoney 持股）
  // 股權分散／大戶加碼排行 2026-11-22 移到本機 launchd（stock_map scripts/cron/local/jobs.sh 的 tdcc）：
  // TDCC 擋 GitHub runner（Errno 101 Network is unreachable），11/14、11/21 兩週全滅。
  // weekly-shareholder-update.yml 只留手動觸發。
  // 內部人持股（月頻資料、每週看一次有沒有換月），2026-10-03 從上面那支拆出來
  '0 2 * * 7':            { workflow: 'weekly-insider-holdings.yml' },                              // 台灣 10:00 週六（主班）
  '20 2 * * 1':           { workflow: 'weekly-insider-holdings.yml', inputs: { final: 'true' }, skipIfWeekSucceeded: true }, // 台灣 10:20 週日（備援；10:00 已被美股財報占用）
  '1 1 * * 1':            { workflow: 'weekly-financials-update.yml' },                             // 台灣 09:01 週日
  '0 2 * * 1':            { workflow: 'update-us-financials.yml' },                                 // 台灣 10:00 週日
  '0 3 * * 7':            { workflow: 'weekly-dividend-update.yml' },                               // 台灣 11:00 週六
  '0 3 * * 1':            { workflow: 'weekly-balance-sheet-update.yml' },                          // 台灣 11:00 週日
  // update-stock-tags 2026-10-28 起不排時間：接在 daily-update 等資料更新之後（workflow_run），見它的 yml。
  // 主動 ETF 持股只在交易日公布；漏掉的那天由下一個交易日最後一班 FinMind 往回補（LOOKBACK_DAYS）。
  '45 9 * * *':            { workflow: 'etf-active-daily.yml', twTradingDayOnly: true },             // 台灣 17:45 交易日（第一次）
  '55 7 * * 2,3,4,5,6':   { workflow: 'market-sentiment.yml', twTradingDayOnly: true },            // 台灣 15:55 交易日（第一次）
  '55 8 * * 2,3,4,5,6':   { workflow: 'market-sentiment.yml', twTradingDayOnly: true },            // 台灣 16:55 交易日（第二次）
  '45 10 * * *':           { workflow: 'etf-active-daily.yml', twTradingDayOnly: true },             // 台灣 18:45 交易日（第二次）
  // 平日的每日更新（三大法人）與融資融券改由下方 WAIT_FOR_DATA_CRON 在資料到齊時才 dispatch；
  // 籌碼題材接在每日更新成功之後（generate-chip-topic.yml 的 workflow_run）。
  // 週六只撿 FinMind 外資持股的補正（週五資料晚一天定案），沒有「今天」可等，維持固定一班。
  '30 11 * * 7':          { workflow: 'daily-update.yml', inputs: { force: 'true' } },             // 台灣 19:30 週六
  '0 12 * * *':           { workflow: 'scraper-mops.yml' },                                         // 台灣 20:00 每天（20:30 通知前刷新）
  '55 12 * * 2,3,4,5,6':  { workflow: 'market-sentiment.yml', twTradingDayOnly: true },            // 台灣 20:55 交易日（第三次）
  '55 13 * * 2,3,4,5,6':  { workflow: 'market-sentiment.yml', twTradingDayOnly: true },            // 台灣 21:55 交易日（第四次，融資融券公布後）
  '05 11 * * 2,3,4,5,6':  { workflow: 'generate-disposition-forecast.yml', twTradingDayOnly: true }, // 台灣 19:05 交易日（提早出爐；價量已結算。此時融資融券款7尚未公布，由下方備援補齊）
  '30 14 * * 2,3,4,5,6':  { workflow: 'generate-disposition-forecast.yml', twTradingDayOnly: true }, // 台灣 22:30 交易日（備援：workflow 開頭會檢查，當天 19:05 已成功就直接結束。排在 23:00 健康檢查之前）
  // 第三輪＝實際推播的那輪（前兩輪 CMoney 資料還沒到齊，端點會 skip）。刻意排在 21:00 而非 20:30：
  // stock_map 的題材訂閱通知也在 20:30，兩則推播撞在同一分鐘；且晚 30 分鐘資料更齊、
  // 推播前等 GitHub Pages 部署的重試次數更少（2026-08-25 實測 20:30 那輪等了 8 分鐘）。
  // 改這裡要同步改 health-check.yml 的『21:00 Active ETF』那筆，否則健康檢查每天報缺班。
  '45 12 * * *':           { workflow: 'etf-active-daily.yml', twTradingDayOnly: true },             // 台灣 20:45 交易日（第三次）
  // 月營收（行事曆＋公司頁），做哪件事由 workflow 依日期判斷：
  // 1～13 號收集公布（申報截止 10 號，抓到 13 號接住假日順延與更正）；15～20 號月中核對（開放資料約 17 號發布）。
  // 觀測站彙總表約 09:00、19:00 重新產生（2026-11-11 實測 08:56、19:00），兩班各接一份：
  // 19:30 拿到當天 19:00 前的申報、記當天，當晚就上網站；09:30 拿到前一晚 19:00 後的、記前一天
  // （tasks.py 依 12:00 前後判斷）。月中核對只在早班。
  '30 1 * * *':           { workflow: 'revenue-announcements.yml', monthDays: [...range(1, 13), ...range(15, 20)] }, // 台灣 09:30 每月 1～13、15～20 號
  '30 11 * * *':          { workflow: 'revenue-announcements.yml', monthDays: range(1, 13) },                       // 台灣 19:30 每月 1～13 號
  '0 19 * * 1':           { workflow: 'cleanup-workflow-runs.yml' },                                // 台灣 03:00 週一（CF 1=Sun, UTC Sun 19:00 = TW Mon 03:00）
  // 市場事件（內部人申報、停券、股東會、經營權、除權息），2026-12 從 stock_map 搬來。
  // 必須早於 stock_map 讀取的 09:15／19:15（update-insider-transfers.yml）。每天都跑：內部人申報週末也可能有。
  '0 1 * * *':            { workflow: 'market-events.yml' },                                        // 台灣 09:00 每天（早班）
  '0 11 * * *':           { workflow: 'market-events.yml' },                                        // 台灣 19:00 每天（晚班：含停券、經營權）
  // 融資快照（開放資料），給 stock_map 融資維持率 06:10 早班；13:45 補班給 14:00。週二～週六＝前一交易日的資料。
  '45 21 * * 2,3,4,5,6':  { workflow: 'margin-open-data.yml' },                                    // 台灣 05:45 週二到週六
  '45 5 * * 3,4,5,6,7':   { workflow: 'margin-open-data.yml' },                                    // 台灣 13:45 週二到週六（補班）
  // 名冊快照（上市櫃公司基本資料 CSV），給 stock_map 名冊（週日 08:30 重建，平日可手動）與英文名對照表。
  '30 23 * * *':          { workflow: 'company-roster.yml', twTradingDayOnly: true },               // 台灣 07:30 交易日
};

// ── Health check ─────────────────────────────────────────────────────────────
// 這裡只負責「叫 health-check.yml 起來跑」。檢查清單、比對邏輯、寄信全在那個
// workflow 裡，**不要在這裡再放一份 CHECK_JOBS**——本檔曾有一份重複清單，只有
// 手動 /health-check 端點會用到，結果與 workflow 那份長期漂移（標籤都已不同）。
//
// 檢查固定 23:00。要被它蓋到的排程一律安排在 23:00 之前收工——處置股備援班原本排
// 23:30，因此長期不在檢查清單內（2026-08-17 那班失敗了整天沒人發現），現已提前到 22:30。

const HEALTH_CHECK_CRON = '0 15 * * *';   // 台灣 23:00
const HEALTH_CHECK_JOB: CronJob = { workflow: 'health-check.yml', inputs: { source: 'scheduled' } };

// ── 平日晚上：資料到齊才開 Actions ────────────────────────────────────────────
// 以前每日更新排 19:30＋21:05、籌碼題材 19:45、融資 21:30，全是猜上游幾點公布
// （19:30 是依單一觀測點推的）。現在每 10 分鐘問一次 FinMind「今天的資料有了嗎」：
// 只查一檔（2330），一個請求不到 1KB，不開 Actions；有了才 dispatch，同一天成功過就不再派。
// 到了 deadline 不管有沒有到齊都派一班——FinMind 故障時照舊有一班跑、照舊被 23:00 健康檢查看到。
// 台股休市日不等也不派（同 twTradingDayOnly）；health-check.yml 的這幾班要標 `tw_trading_day_only`。
interface WaitJob {
  workflow: string;
  inputs?: Record<string, string>;
  /** FinMind 資料集；全部都查得到「今天」才算到齊。要與 workflow 自己的 STALE 判斷同一批資料。 */
  datasets: string[];
  /** 台灣時間（當天第幾分鐘）：從這時開始看，到 deadline 為止。 */
  from: number;
  deadline: number;
  /** 沒有 FINMIND_API_TOKEN 時，到這個時間就當作到齊（＝改版前的固定時間）。 */
  fallback: number;
}

const WAIT_FOR_DATA_CRON = '0,10,20,30,40,50 9,10,11,12,13,14 * * 2,3,4,5,6';  // 台灣 17:00–22:50 週一到週五，每 10 分
const WAIT_JOBS: WaitJob[] = [
  // 三大法人＋估值：FinMind 比證交所 T86 晚 2~3 小時（2026-08-31 觀測 17:05 尚無、19:05 已有）。
  { workflow: 'daily-update.yml', inputs: { force: 'true' },
    datasets: ['TaiwanStockInstitutionalInvestorsBuySellWide', 'TaiwanStockPER'],
    from: 17 * 60, deadline: 21 * 60, fallback: 19 * 60 + 30 },
  // 融資融券（借券同一個發布時點，跟在同一班）。整體融資券約 21:00 公布。
  // deadline 22:30：跑完約 5 分鐘，要在 23:00 健康檢查前收工。
  { workflow: 'margin-trading-update.yml',
    datasets: ['TaiwanStockMarginPurchaseShortSale'],
    from: 20 * 60 + 30, deadline: 22 * 60 + 30, fallback: 21 * 60 + 30 },
];
/** 同一天最多派幾次（資料到了但 workflow 仍失敗時，下一個 10 分鐘會再派）。 */
const WAIT_MAX_RUNS_PER_DAY = 3;

function taiwanClock(now: Date) {
  const tw = new Date(now.getTime() + TAIWAN_OFFSET_MS);
  const day = tw.toISOString().slice(0, 10);
  const startUtc = new Date(Date.UTC(tw.getUTCFullYear(), tw.getUTCMonth(), tw.getUTCDate()) - TAIWAN_OFFSET_MS);
  return { day, minutes: tw.getUTCHours() * 60 + tw.getUTCMinutes(), startUtc };
}

/** 台灣日期是幾號。UTC 23:30 的班在台灣已是隔天，不能用 UTC 日期判斷。 */
export function taiwanMonthDay(now: Date): number {
  return new Date(now.getTime() + TAIWAN_OFFSET_MS).getUTCDate();
}

const TW_CALENDAR_URL = 'https://stock-data-ai.github.io/stock-data/src/data/market/tw-trading-calendar.json';

/**
 * 今天（台北）台股休市嗎——`twTradingDayOnly` 的唯一判斷。規則同 finance_tools/core/trading_day.py 與
 * stock_map 的 tw-trading-calendar.mjs（寬鬆版）：週末休市；日曆涵蓋該年時 closedDates（含颱風等 unscheduled）休市。
 * 日曆讀不到只看星期，寧可多派一班也不漏派。
 */
type TwCalendar = { years?: number[]; closedDates?: string[]; unscheduled?: Record<string, string> };

export async function isTwClosedToday(now = new Date(), calendar?: TwCalendar | null): Promise<boolean> {
  const tw = new Date(now.getTime() + TAIWAN_OFFSET_MS);
  const weekday = tw.getUTCDay();
  if (weekday === 0 || weekday === 6) return true;
  const year = tw.getUTCFullYear();
  const day = `${year}-${String(tw.getUTCMonth() + 1).padStart(2, '0')}-${String(tw.getUTCDate()).padStart(2, '0')}`;
  let cal = calendar;
  if (cal === undefined) {
    try {
      const res = await fetch(TW_CALENDAR_URL, { signal: AbortSignal.timeout(10_000) });
      cal = res.ok ? await res.json() as TwCalendar : null;
    } catch { cal = null; }
  }
  // 格式不對（缺欄位）當成讀不到；颱風停市手動補在 unscheduled，daily-update 重建 closedDates 前也要認得
  if (!cal || !Array.isArray(cal.years) || !cal.years.includes(year)) return false;
  return (Array.isArray(cal.closedDates) && cal.closedDates.includes(day))
    || Object.prototype.hasOwnProperty.call(cal.unscheduled ?? {}, day);
}

/** FinMind 有沒有「今天」這一天的資料（只查 2330）。任何錯誤都當作還沒有。 */
async function finmindHasDay(dataset: string, day: string, token: string): Promise<boolean> {
  const url = `https://api.finmindtrade.com/api/v4/data?dataset=${dataset}&data_id=2330&start_date=${day}&end_date=${day}`;
  try {
    const res = await fetch(url, { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) return false;
    // FinMind 用 HTTP 200 ＋ body.status 表達錯誤（額度、token），只看 res.ok 會誤判
    const body = await res.json() as { status?: number; data?: { date?: string }[] };
    return body.status === 200 && (body.data ?? []).some(r => r.date === day);
  } catch {
    return false;
  }
}

/** 決定這一輪要不要派。純函式，測試用。 */
export function waitDecision(job: WaitJob, minutes: number, todayRuns: { status: string; conclusion: string | null }[] | null,
                             ready: boolean | null): 'dispatch' | 'wait' | 'done' {
  if (minutes < job.from || minutes > job.deadline) return 'wait';
  if (todayRuns?.some(r => r.status !== 'completed' || r.conclusion === 'success')) return 'done';
  if (todayRuns && todayRuns.length >= WAIT_MAX_RUNS_PER_DAY) return 'done';
  const atDeadline = minutes >= job.deadline;
  // 查不到今天的 runs（GitHub API 抖動）：deadline 前寧可等下一輪，免得重複派；到 deadline 照派
  if (!todayRuns && !atDeadline) return 'wait';
  return atDeadline || ready ? 'dispatch' : 'wait';
}

async function waitForData(env: Env, now = new Date()) {
  if (await isTwClosedToday(now)) {
    console.log('skip 等資料到齊: 台股休市日');
    return;
  }
  const { day, minutes, startUtc } = taiwanClock(now);
  const errors: string[] = [];
  for (const job of WAIT_JOBS) {
    if (minutes < job.from || minutes > job.deadline) continue;
    try {
      const runs = await runsSince(job.workflow, startUtc, env.GH_TOKEN);
      if (waitDecision(job, minutes, runs, true) !== 'dispatch') continue;   // 先用不打 FinMind 的條件篩
      const token = env.FINMIND_API_TOKEN;
      const ready = token
        ? (await Promise.all(job.datasets.map(d => finmindHasDay(d, day, token)))).every(Boolean)
        : minutes >= job.fallback;
      if (waitDecision(job, minutes, runs, ready) !== 'dispatch') continue;
      console.log(`${job.workflow}: ${ready ? `${day} 資料到齊` : '到 deadline'}，dispatch`);
      await dispatchWithRetry({ workflow: job.workflow, inputs: job.inputs }, env.GH_TOKEN);
    } catch (err) {
      errors.push(String(err));       // 一支失敗不擋另一支
    }
  }
  if (errors.length) throw new Error(errors.join('\n'));
}

// ── Shared helpers ────────────────────────────────────────────────────────────

async function dispatch(job: CronJob, token: string) {
  const body: Record<string, unknown> = { ref: 'main' };
  if (job.inputs) body.inputs = job.inputs;

  const res = await fetch(
    `https://api.github.com/repos/${REPO}/actions/workflows/${job.workflow}/dispatches`,
    {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'stock-data-cron',
      },
      body: JSON.stringify(body),
    }
  );
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`dispatch ${job.workflow} failed: ${res.status} ${text}`);
  }
}

const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

const TAIWAN_OFFSET_MS = 8 * 3600 * 1000;

/** 本週起點：最近一個台灣週六 00:00（週更任務都從週六開跑）。回傳 UTC。 */
function taiwanWeekStartUtc(now: Date): Date {
  const tw = new Date(now.getTime() + TAIWAN_OFFSET_MS);
  const daysSinceSat = (tw.getUTCDay() + 1) % 7;          // Sat=0, Sun=1, … Fri=6
  const midnight = Date.UTC(tw.getUTCFullYear(), tw.getUTCMonth(), tw.getUTCDate());
  return new Date(midnight - daysSinceSat * 86400 * 1000 - TAIWAN_OFFSET_MS);
}

/**
 * 本週是否已有成功（或仍在跑）的 run。在跑的也算：同一 concurrency group 再 dispatch 只會排隊，
 * 等它成功後又多跑一次。查詢失敗時回 false——寧可多跑一次，也不要因為 API 抖動漏掉備援。
 */
async function weekAlreadyCovered(workflow: string, token: string, now = new Date()): Promise<boolean> {
  const runs = await runsSince(workflow, taiwanWeekStartUtc(now), token);
  return !!runs?.some(r => (r.status === 'completed' && r.conclusion === 'success') || r.status !== 'completed');
}

/** 某支 workflow 自 `since` 起建立的 runs。查詢失敗回 null（呼叫端自己決定怎麼保守）。 */
async function runsSince(workflow: string, since: Date, token: string)
  : Promise<{ status: string; conclusion: string | null }[] | null> {
  const iso = since.toISOString().replace(/\.\d+Z$/, 'Z');
  const url = `https://api.github.com/repos/${REPO}/actions/workflows/${workflow}/runs?created=%3E%3D${iso}&per_page=50`;
  try {
    const res = await fetch(url, {
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'stock-data-cron',
      },
    });
    if (!res.ok) return null;
    const data = await res.json() as { workflow_runs: { status: string; conclusion: string | null }[] };
    return data.workflow_runs;
  } catch {
    return null;
  }
}

async function dispatchWithRetry(job: CronJob, token: string, maxRetries = 3) {
  const delays = [0, 5000, 10000];
  let lastErr: Error | undefined;
  for (let i = 0; i < maxRetries; i++) {
    if (delays[i]) await sleep(delays[i]);
    try { await dispatch(job, token); return; }
    catch (err) { lastErr = err as Error; }
  }
  throw lastErr;
}

async function alertError(message: string, env: Env, subject = '⚠️ Stock Data Cron 失敗通知') {
  const region = env.AWS_SES_REGION || 'ap-northeast-1';
  const payload = JSON.stringify({
    FromEmailAddress: 'noreply@aistockmap.com',
    Destination: { ToAddresses: ['rf9550106@gmail.com'] },
    Content: {
      Simple: {
        Subject: { Data: subject, Charset: 'UTF-8' },
        Body: { Text: { Data: message, Charset: 'UTF-8' } },
      },
    },
  });

  const now = new Date();
  const amzDate = now.toISOString().replace(/[:\-]|\.\d{3}/g, '').slice(0, 15) + 'Z';
  const dateStamp = amzDate.slice(0, 8);
  const host = `email.${region}.amazonaws.com`;
  const payloadHash = await sha256hex(payload);
  const canonicalHeaders = `content-type:application/json\nhost:${host}\nx-amz-date:${amzDate}\n`;
  const signedHeaders = 'content-type;host;x-amz-date';
  const canonicalRequest = ['POST', '/v2/email/outbound-emails', '', canonicalHeaders, signedHeaders, payloadHash].join('\n');
  const credentialScope = `${dateStamp}/${region}/ses/aws4_request`;
  const stringToSign = ['AWS4-HMAC-SHA256', amzDate, credentialScope, await sha256hex(canonicalRequest)].join('\n');
  const signingKey = await getSigningKey(env.AWS_SES_SECRET_ACCESS_KEY, dateStamp, region);
  const signature = await hmacHex(signingKey, stringToSign);

  await fetch(`https://${host}/v2/email/outbound-emails`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Amz-Date': amzDate,
      Authorization: `AWS4-HMAC-SHA256 Credential=${env.AWS_SES_ACCESS_KEY_ID}/${credentialScope}, SignedHeaders=${signedHeaders}, Signature=${signature}`,
    },
    body: payload,
  });
}

async function sha256hex(data: string): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(data));
  return Array.from(new Uint8Array(buf)).map(b => b.toString(16).padStart(2, '0')).join('');
}

async function hmacRaw(key: BufferSource, data: string): Promise<ArrayBuffer> {
  const k = await crypto.subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return crypto.subtle.sign('HMAC', k, new TextEncoder().encode(data));
}

async function hmacHex(key: ArrayBuffer, data: string): Promise<string> {
  const buf = await hmacRaw(key, data);
  return Array.from(new Uint8Array(buf)).map(b => b.toString(16).padStart(2, '0')).join('');
}

async function getSigningKey(secret: string, dateStamp: string, region: string): Promise<ArrayBuffer> {
  const k = await hmacRaw(new TextEncoder().encode('AWS4' + secret), dateStamp);
  const kr = await hmacRaw(k, region);
  const ks = await hmacRaw(kr, 'ses');
  return hmacRaw(ks, 'aws4_request');
}

export default {
  async scheduled(event: ScheduledEvent, env: Env, _ctx: ExecutionContext) {
    if (event.cron === HEALTH_CHECK_CRON) {
      try {
        await dispatchWithRetry(HEALTH_CHECK_JOB, env.GH_TOKEN);
        return;
      } catch (err) {
        await alertError(String(err), env);
        throw err;
      }
    }

    if (event.cron === WAIT_FOR_DATA_CRON) {
      try {
        await waitForData(env);
        return;
      } catch (err) {
        await alertError(String(err), env);
        throw err;
      }
    }

    const job = CRON_MAP[event.cron];
    if (!job) {
      await alertError(`Unknown cron: ${event.cron}`, env);
      throw new Error(`Unknown cron: ${event.cron}`);
    }
    if (job.monthDays && !job.monthDays.includes(taiwanMonthDay(new Date()))) return;
    if (job.twTradingDayOnly && await isTwClosedToday()) {
      console.log(`skip ${job.workflow}: 台股休市日`);
      return;
    }
    try {
      if (job.skipIfWeekSucceeded && await weekAlreadyCovered(job.workflow, env.GH_TOKEN)) {
        console.log(`skip ${job.workflow}: 本週已成功或仍在執行`);
        return;
      }
      await dispatchWithRetry(job, env.GH_TOKEN);
    } catch (err) {
      await alertError(String(err), env);
      throw err;
    }
  },

  async fetch(request: Request, env: Env, _ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname !== '/health-check') return new Response('Not Found', { status: 404 });

    const auth = request.headers.get('Authorization');
    if (auth !== `Bearer ${env.GH_TOKEN}`) return new Response('Unauthorized', { status: 401 });

    // 手動觸發照寄（全部正常也寄），每日排程那份才是「只有異常才寄」
    await dispatchWithRetry({ ...HEALTH_CHECK_JOB, inputs: { source: 'manual' } }, env.GH_TOKEN);
    return new Response('Health check workflow dispatched.', { status: 200 });
  },
};
