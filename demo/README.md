# LinkedIn 示範 Demo（第 2 版）

全部為虛構資料。檔案：

- `payroll-ai-demo.pdf`：兩頁簡介（第 1 頁繁體中文、第 2 頁英文）。
- `demo-video.mp4`：約 2.5 分鐘示範影片（中英字幕內嵌、無聲音，適合 LinkedIn 自動播放）。
- `site/`：互動網頁（`index.html`、`data.js`、清冊與薪資單圖片），已發布為 claude.ai artifact。
- `shots/`：同一次計薪的薪資清冊 Excel／PDF 與兩份薪資單 PDF（可直接附在貼文）。
- `linkedin-post.md`：貼文草稿。

## 示範情境（一個月）

1. 11 月入帳（含固定津貼）。
2. 人工輸入津貼表與 12 月加班表（E007 加班 48 小時：超過 46 小時上限）。
3. 第一封客戶 email（`sample_email.txt`）：8 條指令。程式通過 5 條，經人工核准；擋下 3 條，包括經 email 寄來的加班、主檔查無的人員與特休。
   11 月漏報的病假自動轉為 12 月前期調整。
4. 試算 v1。
5. 第二封 email（`sample_email_2.txt`）：半日病假、到職獎金。接著試算 v2，網頁逐格比較 v1 與 v2。
6. 入帳 v3：薪資清冊（CSV／Excel／PDF）、薪資單（含年度累計）、轉帳檔、GL、扣繳與二代健保明細。

## 數字從何而來

所有金額都由 `python demo/build_demo.py` 以真實程式計算。腳本會把示範資料與設定複製到暫存資料夾，不會更動 repo 的 `data/` 與 `config/`。

AI 讀取 email 這一步使用預先準備的 `sample_extraction*.json`（網頁已註明）；之後的檢查、審批、計薪與版本全部是程式的實際輸出。

修改計薪程式後需重新產出：

1. 執行 `python demo/build_demo.py`。
2. 以 Playwright 重新截圖與錄製影片（`demo/pdf/overview.html` 列印成 PDF）。

## 入職模組示範（英文畫面）

- 開啟 `demo/onboarding/site/index.html`（直接用瀏覽器開啟，不需伺服器）。
- 四封虛構 offer email 經真實程式處理：AI 讀取（示範使用預先準備的結果，已標明）、規則檢查、人工核准／修改／拒絕，之後一個入職事件交給 HRIS、合約、薪資與通知（通知僅為模擬，不會寄出）。
- 重新產生畫面資料：

```bash
python demo/onboarding/build_onboarding.py
```
