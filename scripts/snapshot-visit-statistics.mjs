import { appendFile, mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as delay } from "node:timers/promises";
import {
  countsAtLeast,
  isVisitSnapshot,
  readBusuanziCounts,
  snapshotAgeHours,
  snapshotDate,
  VISIT_PROVIDER,
  VISIT_SITE_URL,
  VISIT_SNAPSHOT_STALE_HOURS,
} from "../src/lib/visit-statistics.ts";

const root = fileURLToPath(new URL("../", import.meta.url));
const snapshotPath = join(root, "statistics/visit-statistics.json");
const historyDirectory = join(root, "statistics/visit-history");
const endpoint = "https://cdn.busuanzi.cc/api.php";
const maxAttempts = 3;
const requestTimeout = 30_000;
const maxRetryDelay = 120_000;
const runUrl = process.env.GITHUB_RUN_ID
  ? `${process.env.GITHUB_SERVER_URL}/${process.env.GITHUB_REPOSITORY}/actions/runs/${process.env.GITHUB_RUN_ID}`
  : null;

async function writeSummary(content) {
  if (process.env.GITHUB_STEP_SUMMARY) {
    await appendFile(process.env.GITHUB_STEP_SUMMARY, content);
  }
}

class CaptureError extends Error {
  constructor(message, kind, retryable) {
    super(message);
    this.kind = kind;
    this.retryable = retryable;
  }
}

function retryAfterMilliseconds(value) {
  if (!value) return null;
  if (/^\d+$/.test(value.trim())) return Number(value) * 1_000;
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? Math.max(0, timestamp - Date.now()) : null;
}

function retryDelay(attempt, retryAfter) {
  const requested = retryAfterMilliseconds(retryAfter);
  // Do not retry earlier than requested or hold the runner indefinitely.
  if (requested !== null && requested > maxRetryDelay) return null;
  const backoff = 30_000 * 2 ** (attempt - 1) + Math.floor(Math.random() * 5_000);
  return Math.max(backoff, requested ?? 0);
}

function errorMessage(error) {
  if (error instanceof Error && error.cause instanceof Error) {
    return `${error.message}: ${error.cause.message}`;
  }
  return error instanceof Error ? error.message : String(error);
}

async function main() {
  const previous = JSON.parse(await readFile(snapshotPath, "utf8"));
  if (!isVisitSnapshot(previous)) {
    throw new Error("已保存的访问统计格式无效；停止采集，避免覆盖备份，请从 Git 历史恢复该文件。");
  }

  let latest = previous;
  let lastError = null;
  let failureKind = null;
  const attempts = [];

  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    const startedAt = Date.now();
    const diagnostics = { endpoint, httpStatus: null, cfRay: null, server: null, contentType: null, retryAfter: null };
    try {
      // Match the existing 3.6.9 browser script's POST body and site identity.
      // This endpoint records a visit as well as returning the site's counters.
      const response = await fetch(endpoint, {
        method: "POST",
        headers: {
          "Content-Type": "text/plain;charset=UTF-8",
          Origin: new URL(VISIT_SITE_URL).origin,
          Referer: VISIT_SITE_URL,
        },
        body: JSON.stringify({ url: VISIT_SITE_URL, referrer: "" }),
        signal: AbortSignal.timeout(requestTimeout),
        redirect: "error",
      });
      Object.assign(diagnostics, {
        httpStatus: response.status,
        cfRay: response.headers.get("cf-ray"),
        server: response.headers.get("server"),
        contentType: response.headers.get("content-type"),
        retryAfter: response.headers.get("retry-after"),
      });
      if (!response.ok) {
        // Release error bodies without persisting CDN error pages as counter data.
        await response.body?.cancel().catch(() => {});
        throw new CaptureError(
          `统计接口返回 HTTP ${response.status}`,
          response.status >= 500 ? "provider-unavailable" : "http-error",
          [408, 425, 429].includes(response.status) || response.status >= 500,
        );
      }

      let payload;
      try {
        payload = await response.json();
      } catch (error) {
        if (!(error instanceof SyntaxError)) throw error;
        throw new CaptureError("统计接口响应不是有效 JSON", "invalid-response", false);
      }
      const counts = readBusuanziCounts(payload);
      if (!counts) {
        throw new CaptureError("统计接口没有返回有效的全站 UV/PV（必须为正整数，且 PV ≥ UV）", "invalid-counts", false);
      }
      if (!countsAtLeast(counts, previous)) {
        throw new CaptureError(
          `计数倒退：接口 UV=${counts.siteUv}、PV=${counts.sitePv}；已保存 UV=${previous.siteUv}、PV=${previous.sitePv}`,
          "counter-regression",
          false,
        );
      }

      const checkedAt = new Date().toISOString();
      latest = { ...previous, ...counts, source: "api", updatedAt: checkedAt };
      attempts.push({ attempt, checkedAt, status: "success", ...counts, ...diagnostics, elapsedMs: Date.now() - startedAt });
      lastError = null;
      failureKind = null;
      break;
    } catch (error) {
      lastError = errorMessage(error);
      failureKind = error instanceof CaptureError
        ? error.kind
        : ["TimeoutError", "AbortError"].includes(error?.name) ? "timeout" : "network-error";
      const retryable = error instanceof CaptureError ? error.retryable : true;
      const waitMs = retryable && attempt < maxAttempts ? retryDelay(attempt, diagnostics.retryAfter) : null;
      attempts.push({
        attempt,
        checkedAt: new Date().toISOString(),
        status: "failure",
        error: lastError,
        failureKind,
        retryable,
        nextRetryDelayMs: waitMs,
        ...diagnostics,
        elapsedMs: Date.now() - startedAt,
      });
      console.warn(`访问统计采集 ${attempt}/${maxAttempts} 失败：${lastError}`);
      if (waitMs === null) break;
      console.log(`等待 ${Math.ceil(waitMs / 1_000)} 秒后重试。`);
      await delay(waitMs);
    }
  }

  const checkedAt = new Date().toISOString();
  const status = lastError === null ? "success" : "failure";
  const ageHours = snapshotAgeHours(latest);
  const stale = ageHours >= VISIT_SNAPSHOT_STALE_HOURS;
  const lastCheck = {
    checkedAt, status, attempts: attempts.length, error: lastError, failureKind,
    snapshotAgeHours: ageHours, stale, runUrl,
  };
  const record = {
    checkedAt,
    provider: VISIT_PROVIDER,
    siteUrl: VISIT_SITE_URL,
    status,
    snapshot: {
      updatedAt: latest.updatedAt,
      source: latest.source,
      siteUv: latest.siteUv,
      sitePv: latest.sitePv,
    },
    attempts,
    error: lastError,
    failureKind,
    snapshotAgeHours: ageHours,
    stale,
    runUrl,
  };

  await mkdir(historyDirectory, { recursive: true });
  const month = snapshotDate({ ...latest, updatedAt: checkedAt }).slice(0, 7);
  await appendFile(join(historyDirectory, `${month}.jsonl`), `${JSON.stringify(record)}\n`);
  const temporaryPath = `${snapshotPath}.tmp`;
  await writeFile(temporaryPath, `${JSON.stringify({ ...latest, lastCheck }, null, 2)}\n`);
  await rename(temporaryPath, snapshotPath);

  if (process.env.GITHUB_OUTPUT) {
    await appendFile(process.env.GITHUB_OUTPUT, `record_saved=true\ncapture_status=${status}\nfailure_kind=${failureKind ?? ""}\n`);
  }

  const summary = [
    "## 每日访问统计备份",
    "",
    `- 采集时间：${checkedAt}`,
    `- 采集结果：${status === "success" ? "成功，已更新备份" : "失败，保留上次有效计数"}`,
    `- 累计访客：${latest.siteUv}`,
    `- 累计浏览：${latest.sitePv}`,
    `- 有效计数保存时间：${latest.updatedAt}（${latest.source === "manual" ? "手动记录" : "原统计接口"}）`,
    `- 请求次数：${attempts.length}`,
    `- 备份距今：${ageHours} 小时${stale ? "（已超过 48 小时，请处理统计源故障）" : ""}`,
    "- 本地记录：已写入；Git 推送与 artifact 上传结果见后续保存步骤。",
    `- 每次尝试和故障原因见 statistics/visit-history/${month}.jsonl`,
    "",
  ];
  if (failureKind === "provider-unavailable") {
    summary.push("统计服务返回上游错误；HTTP 522 通常表示 CDN 回源连接超时，需要统计服务提供方恢复。延长本地超时不能修复已返回的 522。", "");
  }
  if (lastError) summary.push("采集错误：", "", "```text", lastError, "```", "");
  await writeSummary(`${summary.join("\n")}\n`);
  if (stale) console.warn(`::warning title=访问统计备份已过期::有效计数已 ${ageHours} 小时未更新，仍保留 ${latest.updatedAt} 的记录。`);
  console.log(`已保存 ${status} 记录；当前备份 UV=${latest.siteUv}、PV=${latest.sitePv}（${latest.updatedAt}）。`);
  if (lastError) process.exitCode = 1;
}

main().catch(async (error) => {
  const message = errorMessage(error);
  console.error(message);
  process.exitCode = 1;
  await writeSummary(`## 访问统计备份未完成\n\n\`\`\`text\n${message}\n\`\`\`\n`);
});
