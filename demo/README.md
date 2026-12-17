# LinkedIn 示範 Demo（第 2 版）

全部假資料。檔案：

- `payroll-ai-demo.pdf`：兩頁簡介（第 1 頁繁中、第 2 頁英文）。
- `demo-video.mp4`：約 2.5 分鐘示範片（中英字幕燒入，冇聲，啱 LinkedIn 自動播放）。
- `site/`：互動網頁（`index.html`、`data.js`、清冊同糧單圖片），已放上 claude.ai artifact。
- `shots/`：同一次計薪嘅薪資清冊 Excel／PDF 同兩份糧單 PDF（可以直接附喺帖文）。
- `linkedin-post.md`：帖文草稿。

## 示範情境（一個月）

1. 11 月入帳（有固定津貼）。
2. 人手輸入津貼表同 12 月加班表（E007 加班 48 小時：超過 46 小時上限）。
3. 第一封客戶 email（`sample_email.txt`）：8 條指令。程式通過 5 條，由人批准；擋下 3 條，包括經 email 寄嚟嘅加班、主檔冇嘅人同特休。
   11 月漏報病假會自動轉做 12 月前期調整。
4. 試算 v1。
5. 第二封 email（`sample_email_2.txt`）：半日病假、到職獎金。然後試算 v2，網頁逐格比較 v1 同 v2。
6. 入帳 v3：薪資清冊（CSV／Excel／PDF）、糧單（年度累計）、轉帳檔、GL、扣繳同二代健保明細。

## 數字點嚟

所有金額都由 `python demo/build_demo.py` 用真程式計出。腳本將 demo 資料同設定複製去暫存資料夾，repo 嘅 `data/` 同 `config/` 唔會改。

AI 讀 email 嗰一步用預先寫好嘅 `sample_extraction*.json`（網頁有寫明）；之後嘅檢查、審批、計薪、版本全部係程式實際輸出。

改咗計薪程式之後要重新出：

1. 行 `python demo/build_demo.py`。
2. 用 Playwright 重新截圖同錄片（`demo/pdf/overview.html` 印成 PDF）。

## 入職模組示範（英文畫面）

- 打開 `demo/onboarding/site/index.html`（直接用瀏覽器開，唔使伺服器）。
- 四封虛構 offer email 經真程式處理：AI 讀（示範用預先寫好嘅結果，有標明）、規則檢查、人批核／修改／拒絕，之後一個入職事件交畀 HRIS、合約、糧單同通知（通知只係模擬，冇寄出）。
- 重新產生畫面資料：

```bash
python demo/onboarding/build_onboarding.py
```
