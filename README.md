# How To Fail — Podcast Auto-Sync Archive Engine (`htf-engine`)

**高忠實度 Podcast 自動同步歸檔引擎（GitHub Actions 免費 Runner 版）**

持續追蹤 *How To Fail With Elizabeth Day* 官方 RSS（`https://feeds.megaphone.fm/howtofail`），自動完成下載、32 kbps mono 轉檔、超長分段（≤60 分鐘）、字幕對齊、聽眾向中文導讀、官方原圖封面套用與頻道排序，並透過 `pit-status/1` 協議回報完成度供中樞倉 `routines` 巡檢。

---

## 設計目的與不可動搖不變式

1. **雙頻道分流（存量 `main` 帳號）**：
   - 主頻道：`How To Fail With Elizabeth Day`（常規訪談）
   - 特別篇頻道：`How To Fail - Specials`（`History's Greatest Fails`、Bonus、Trailer、衍生系列等，由 `SPECIAL_RE` 自動分流）
2. **誠實字幕政策（`HTF_SUB_SOURCE=official-or-ai`）**：
   - RSS 附官方 `<podcast:transcript>` 時優先採用；否則走上游平台伺服器端 AI 字幕（`BatchAiSubtitle` → `subsync` 輪詢完成 → `BatchHighlightSubtitle` + 導讀補全）。絕不私自跑第三方 ASR 或偽造字幕。
3. **官方封面與乾淨門面**：
   - 每集直接套用官方 RSS artwork（即傳即用，應對 ~80s fid GC）；描述保留出版方英文原文並於前段加入中文導讀與真實開場金句。
4. **跨倉共用核心層與槽位協作**：
   - 內含與 `routines`、`tf-engine` 三倉位元組 100% 一致的 `media_core.py`、`ntfy.py` 與 `eudic_slots.py` v3（由 B1/B2 漂移檢查與同步閘守衛）。純封面／導讀編輯 POST 不佔用 600s 音訊轉碼槽位。
5. **快取衛生**：
   - 音訊暫存一律寫在系統暫存目錄（`/tmp/htf_audio`）並於單集結束後清除，不進 `state/`，防止 `actions/cache` 膨脹。

---

## Workflows

| Workflow | 觸發方式 | 說明 |
|---|---|---|
| `htf-sync` (`.github/workflows/sync.yml`) | 每 4 小時 `:03`（與 TFF 錯峰）+ 手動 | 啟用 TCP BBR → pyflakes / unittest → RSS diff 同步新集 → `subsync` 字幕收尾 → `pit_report.py` 產出 `trail/pit-status.json` → commit 審計帳本。 |
| `htf-audit` (`.github/workflows/audit.yml`) | 每月 1 日 `04:03 UTC` + 手動 | 直接全分頁掃描主頻道＋`How To Fail - Specials` 活體清單與編輯頁，稽核封面、導讀、可見時間戳與 LRC 漂移。 |
| `htf-keepalive` (`.github/workflows/keepalive.yml`) | 每 6 小時 + 手動 | 心跳 commit（防 60 天不活動停排程）＋靜音 ntfy 存活回報。 |
| `htf-login` (`.github/workflows/login.yml`) | 手動 | 帳密重新登入並加密寫回會話 Cookie Secret。 |
| `htf-rotate` (`.github/workflows/rotate.yml`) | 僅手動（已停排程） | 早期封面輪換安全閥；實測封面可持久留存，已關閉每小時排程以消除槽位爭搶。 |

---

## Secrets 契約

| Secret | 必要性 | 用途 |
|---|---|---|
| `EUDIC_COOKIE` | 必要 | 目標平台登入會話 Cookie（過期時由 `auto_relogin` 自動刷新）。 |
| `EUDIC_USER` / `EUDIC_PASS` | 必要 | 自動重登與 `htf-login` 憑證。 |
| `GH_PAT` | 必要 | 寫回會話 Secret，並與 `routines` 協調跨倉槽位。 |
| `NTFY_TOPIC` | 建議 | 失敗告警、稽核報告與靜音 keepalive。 |
| `NTFY_PROGRESS_TOPIC` | 可選 | 新集同步與字幕完成等進度通知分流。 |

---

## 本機檢查

```bash
python3 -m pyflakes htf_engine.py pit_report.py media_core.py ntfy.py eudic_slots.py
python3 -m unittest discover -s tests -v
```

更多維運脈絡見中樞倉 [`routines/MECHANISMS.md`](https://github.com/b921603/routines/blob/main/MECHANISMS.md) 與 `docs/DEPLOY.md`。
