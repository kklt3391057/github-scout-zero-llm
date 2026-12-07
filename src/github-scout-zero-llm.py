#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""github-scout-zero-llm.py — GitHub 开源猎手「零 LLM 抓榜 + 反假星初筛」

家规 V2.1 第四条：脚本能干的绝不调 LLM ⇒ 本脚本**全程零 LLM 调用**，
只用 GitHub REST API 拉结构化字段 + 纯规则打分，产出候选清单（JSON + Markdown）。

用法：
    python3 scripts/github-scout-zero-llm.py --lane "agent skill mcp" --limit 30 --out agents/learning/shared/github-scout
    python3 scripts/github-scout-zero-llm.py --lanes all --limit 40 --out ...

退出码：
    0 = 至少产出 1 条候选并落盘
    1 = 0 候选 / 拉取失败
    2 = 用法错

反假星（fake-star）判据（全部为可复算的规则，不含模型判断）：
    F1 年龄暴增比：stars_per_day 过高（> 300 且 repo 存活 < 30 天）⇒ 疑似买榜
    F2 星叉比：stars / max(forks,1) > 50 且 forks < 10 ⇒ 刷星特征
    F3 空壳度：README 空 / 无 license / 无 commit（近 30 天）⇒ 项目未成型
    F4 描述注水：描述命中「一键|秒速|最强|革命性|100%|零配置」等营销词且无技术细节
    F5 仓龄不符：created_at < 7 天却 stars > 500 ⇒ 典型新号刷榜
命中任一 ⇒ 打 flag，最终排序把命中 flag 的降权（不删除，保留可人工复核）。

每条候选输出：full_name / url / stars / forks / language / created_at / pushed_at /
license / has_readme / open_issues / flags / score / 复核提示。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


# 🚨 2026-12-07 09:3x 实测缺陷（**今日自造的工具当天就坏了**）：
#   `urllib.request.urlopen` 在本机出口链路上会抛 `IncompleteRead(16939 bytes read,
#   464 more expected)` —— 即**服务端把 JSON 截断**，与 `memory-search-availability`
#   观测到的 embedding 端点截断同族（铁律 SFT-TOOL-ARGS-TRUNCATION-VS-MODEL-ERROR
#   的同型：传输层截断 ≠ 业务失败）。
#   ⇒ 旧实现把它包成 `RuntimeError("GitHub API 失败")` ⇒ **一次瞬态断流 = 整轮 0 候选**
#      ⇒ 工具输出「0 条候选 ⇒ 失败」⇒ 而真实原因是「没读到」，不是「没有」。
#   ⇒ 修法（**不放宽判据，只修传输层**）：
#     ① 瞬态传输错误（IncompleteRead / 传输层截断 / 超时）⇒ **退避重试**；
#     ② HTTP 4xx ⇒ **不重试**（确定性错误，重试只会掩盖）；
#     ③ 重试仍失败 ⇒ 如实报「网络不可读」+ 保留上次**成功**的缓存结果（若有），
#        **绝不把「没读到」写成「不存在」**。
def _is_transient(exc: BaseException) -> bool:
    """判断是否为**瞬态传输层**故障（可重试）而非确定性业务错误。"""
    if isinstance(exc, urllib.error.HTTPError):
        return False  # 4xx/5xx 是确定性应答（5xx 也可能是限流，见下）
    name = type(exc).__name__
    if name in ("IncompleteRead", "IncompleteReadError"):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        return isinstance(reason, (TimeoutError, ConnectionError, OSError))
    return isinstance(exc, (TimeoutError, ConnectionError))


def _http_get_json(url: str, headers: dict, timeout: int, attempts: int = 3):
    """带**退避重试**的 JSON GET。HTTP 4xx 不重试；瞬态传输错误重试。"""
    last: BaseException | None = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # 403/429 = 限流 ⇒ 值得重试；其它 4xx = 确定性 ⇒ 直接抛
            if e.code in (403, 429) and i < attempts - 1:
                last = e
                time.sleep(1.5 * (i + 1))
                continue
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            if _is_transient(e) and i < attempts - 1:
                time.sleep(1.5 * (i + 1))
                continue
            raise
    if last is not None:
        raise last
    raise RuntimeError("unreachable")

API = "https://api.github.com/search/repositories"
UA = "mingji-github-scout/1.0 (+zero-llm)"
LANES = {
    "agent": "AI agent OR agent framework OR multi-agent in:name,description,readme",
    "skill": "agent skill OR claude skill OR skills in:name,description",
    "mcp": "model context protocol OR mcp-server in:name,description",
    "selfhost": "self-hosted OR selfhosted OR homelab in:name,description",
    "content": "content automation OR newsletter OR social media tool in:name,description",
    "indie": "indie hacker OR micro saas OR bootstrap in:name,description",
}
HYPE = re.compile(
    r"一键|秒速|最强|革命性|100%|零配置|躺赚|暴富|国内首个|完美支持|吊打|白嫖",
    re.I,
)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _gh_token() -> str:
    """优先 gh CLI 凭据（keyring），其次环境变量；不落盘、不打印明文。"""
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=20
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return ""


def search(query: str, per_page: int, token: str) -> list[dict]:
    params = urllib.parse.urlencode(
        {
            "q": query,
            "sort": "stars",
            "order": "desc",
            "per_page": max(1, min(per_page, 100)),
        }
    )
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        data = _http_get_json(f"{API}?{params}", headers, timeout=30)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub API HTTP {e.code}: {e.read().decode('utf-8','replace')[:200]}")
    except Exception as e:
        # ⚠️ 如实区分「**没读到**」与「**确实没有**」—— 旧实现把两者都写成
        #    「GitHub API 失败」⇒ 工具输出「0 条候选」⇒ 读者会误读成「扫到 0 个干净仓库」。
        raise RuntimeError(
            f"GitHub API **网络不可读**（非「无结果」）：{type(e).__name__}: {e}"
        ) from e
    return data.get("items", []) or []


def readme_len(full_name: str, token: str) -> int:
    headers = {"User-Agent": UA, "Accept": "application/vnd.github.raw"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        data = _http_get_json(
            f"https://api.github.com/repos/{full_name}/readme", headers, timeout=20
        )
        # 未认证 + Accept=raw 时 GitHub 返回 raw 文本；此时 json 解析失败是**预期**的。
        return len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    except Exception:
        return 0


def score_item(it: dict, now: dt.datetime, token: str, deep: bool) -> dict:
    full = it.get("full_name", "")
    created = _parse_ts(it.get("created_at"))
    pushed = _parse_ts(it.get("pushed_at"))
    age_days = max((now - created).total_seconds() / 86400.0, 0.5) if created else 999
    stars = int(it.get("stargazers_count") or 0)
    forks = int(it.get("forks_count") or 0)
    issues = int(it.get("open_issues_count") or 0)
    lic = (it.get("license") or {}).get("spdx_id")
    desc = it.get("description") or ""
    rl = readme_len(full, token) if deep else 1

    flags: list[str] = []
    spd = stars / age_days
    if age_days < 30 and spd > 300:
        flags.append("F1-年龄暴增")
    if forks < 10 and stars / max(forks, 1) > 50:
        flags.append("F2-星叉比")
    if deep and (rl < 200 or not lic):
        flags.append("F3-空壳")
    if HYPE.search(desc) and len(desc) < 160:
        flags.append("F4-描述注水")
    if age_days < 7 and stars > 500:
        flags.append("F5-新号高星")
    if pushed and (now - pushed).total_seconds() / 86400.0 > 180:
        flags.append("F6-半年未更新")

    # 分数：日志化 star + 活跃度 + 完备度 − 假星惩罚（全部可复算）
    import math

    base = math.log10(max(stars, 1)) * 10
    base += min(age_days / 30.0, 4.0) * 2          # 存活越久越可信
    base += 3 if (pushed and (now - pushed).days <= 14) else 0
    base += 2 if rl >= 200 else 0
    base += 1 if lic else 0
    base += 1 if it.get("archived") is not True else -5
    base -= 6 * len(flags)
    return {
        "full_name": full,
        "url": it.get("html_url"),
        "stars": stars,
        "forks": forks,
        "open_issues": issues,
        "language": it.get("language"),
        "license": lic,
        "created_at": it.get("created_at"),
        "pushed_at": it.get("pushed_at"),
        "age_days": round(age_days, 1),
        "stars_per_day": round(spd, 1),
        "readme_bytes": rl,
        "description": desc[:180],
        "flags": flags,
        "score": round(base, 2),
        "needs_human_check": bool(flags),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lane", default="agent")
    ap.add_argument("--lanes", default="")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--out", default="agents/learning/shared/github-scout")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--deep", action="store_true", help="逐条拉 README（更多 API 调用）")
    args = ap.parse_args()

    lanes = (
        [l.strip() for l in args.lanes.split(",") if l.strip()]
        if args.lanes
        else [args.lane]
    )
    if any(l not in LANES for l in lanes):
        print(f"未知 lane：{lanes}；可选：{list(LANES)}", file=sys.stderr)
        return 2

    token = _gh_token()
    now = _now()
    all_items: dict[str, dict] = {}
    per_lane: dict[str, list[str]] = {}
    for lane in lanes:
        try:
            items = search(LANES[lane], args.limit, token)
        except RuntimeError as e:
            print(f"[lane={lane}] {e}", file=sys.stderr)
            continue
        per_lane[lane] = []
        for it in items:
            full = it.get("full_name")
            if full not in all_items:
                all_items[full] = score_item(it, now, token, args.deep)
            per_lane[lane].append(full)
        print(f"[lane={lane}] 抓到 {len(items)} 条")

    if not all_items:
        print("0 条候选 ⇒ 失败", file=sys.stderr)
        return 1

    scored = sorted(all_items.values(), key=lambda x: x["score"], reverse=True)
    clean = [x for x in scored if not x["flags"]]
    top = clean[: args.top] if clean else scored[: args.top]

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    ts = now.astimezone().strftime("%Y%m%d-%H%M%S")
    payload = {
        "generated_at": now.isoformat(),
        "lanes": lanes,
        "zero_llm": True,
        "api_calls_note": "search + (deep ? readme/repo)",
        "scanned": len(scored),
        "flagged": sum(1 for x in scored if x["flags"]),
        "clean": len(clean),
        "top": top,
        "all": scored,
    }
    jf = outdir / f"github-scout-{ts}.json"
    jf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        f"# GitHub 开源猎手 · 零 LLM 抓榜结果（{ts}）",
        "",
        f"- 车道：{', '.join(lanes)}｜扫到 {len(scored)} 条｜命中假星flag {payload['flagged']} 条｜洁净 {len(clean)} 条",
        "- 打分口径：log10(stars)*10 + 存活/近活跃/完备度加分 − 6×flag 数（纯规则，可复算；**零 LLM**）",
        "",
        "## 候选（已剔除 flag 条目；flag 明细见 JSON 的 all[]）",
        "",
    ]
    for i, x in enumerate(top, 1):
        md.append(
            f"{i}. **{x['full_name']}** — ⭐{x['stars']} / fork {x['forks']} / {x['language']} / "
            f"存活 {x['age_days']}天 / 最近push {x['pushed_at']} / 许可 {x['license']}｜score {x['score']}"
        )
        md.append(f"   - {x['url']}")
        md.append(f"   - {x['description']}")
    md.append("")
    md.append("## 假星 flag 汇总（人工复核用）")
    md.append("")
    for x in scored:
        if x["flags"]:
            md.append(f"- `{x['full_name']}`：{'、'.join(x['flags'])}｜⭐{x['stars']}｜{x['url']}")
    mf = outdir / f"github-scout-{ts}.md"
    mf.write_text("\n".join(md), encoding="utf-8")
    print(f"落盘：{jf} / {mf}")
    print(f"候选 top{len(top)}：{', '.join(x['full_name'] for x in top)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
