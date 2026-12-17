# Who owns each step / 每一步由誰負責

Three owners only. **AI** reads and drafts. **Rules** (ordinary code, no AI) check, calculate and write records. **Human** approves, edits or rejects.
只有三種負責者：**AI** 負責閱讀和草擬；**規則**（一般程式，不用 AI）負責檢查、計算和寫入紀錄；**人** 負責批准、修改或拒絕。

| # | Step | Owner | Why this owner |
|---|------|-------|----------------|
| 1 | Receive the offer email | Rules | Nothing to judge; code reads the email as plain text and logs its arrival. |
| 2 | Pull out the values (name, start date, salary, bank...) | AI | Free-text emails vary; reading them is what AI is good at. Every value must come with the exact sentence it was copied from. |
| 3 | Check every value against the email and the HR records | Rules | A value whose sentence is not in the email is rejected. Duplicates, conflicts, minimum wage, closed payroll months and hidden instructions are checked by code, the same way every time. |
| 4 | Work out statutory deadlines (labour insurance, health insurance, pension) | Rules | Dates from the law, calculated by code, with the official source link. AI never calculates a date or an amount. |
| 5 | Draft the "missing information" message | AI wording, Rules content | Rules decide what to ask and to whom; AI only words it. Bank details are only ever asked for through a secure form. Anything odd falls back to a fixed template. |
| 6 | Send the message | Human | Nothing leaves the building without a person. |
| 7 | Approve, edit or reject on one page | Human | Judgment and accountability. The page shows who filled each field (AI, rules or human). |
| 8 | Four-eyes check on the approver | Rules | The hiring manager, the sender, or whoever edited salary, bank or dates cannot approve. Payroll needs a second, different person. |
| 9 | Create the hire event, HRIS record and worker ID | Rules | One approved record feeds everything after it, so HR, payroll and finance use the same data. |
| 10 | Fill the contract | Rules | From an approved template only. No AI-written clauses. |
| 11 | Hand the hire to payroll | Rules, then Human | It arrives as an instruction in the existing payroll process; the payroll team approves it there. No payroll calculation was changed. |
| 12 | Task notices for IT, the manager and payroll | Rules | Written to a log and marked "SIMULATED - not sent". |
| 13 | Check HRIS and payroll still agree | Rules | Field-by-field comparison on request; differences are reported, never silently fixed. |

## 中文版

| # | 步驟 | 負責 | 原因 |
|---|------|------|------|
| 1 | 收取 offer email | 規則 | 無需判斷；程式以純文字讀取並記錄收件。 |
| 2 | 抽取資料（姓名、到職日、月薪、銀行帳號等） | AI | email 寫法各異，閱讀正是 AI 所長；每個值必須附上原文句子。 |
| 3 | 逐項核對 email 和人事紀錄 | 規則 | 原文找不到的值一律不用；重複、矛盾、最低工資、已入帳月份、隱藏指令全部由程式檢查，每次標準一致。 |
| 4 | 計算法定期限（勞保、健保、勞退） | 規則 | 按法例由程式計算，並附官方來源；AI 不計算任何日期或金額。 |
| 5 | 草擬補資料訊息 | 內容由規則決定，AI 只負責措辭 | 問甚麼、問誰由規則決定；銀行帳號只經安全表格索取；任何異常即改用固定範本。 |
| 6 | 寄出訊息 | 人 | 任何對外訊息都要由人寄出。 |
| 7 | 單頁批准、修改或拒絕 | 人 | 判斷和問責；頁面顯示每個欄位由 AI、規則還是人填寫。 |
| 8 | 批核人四眼檢查 | 規則 | 用人主管、寄件人、改過月薪／銀行／日期的人不能批；薪資部門要由另一人批核。 |
| 9 | 建立入職事件、HRIS 紀錄、員工編號 | 規則 | 同一份已批准資料供後續所有流程使用，人事、薪資、財務數據一致。 |
| 10 | 填寫合約 | 規則 | 只用已核准範本，沒有 AI 撰寫的條款。 |
| 11 | 交給薪資 | 規則，然後人 | 以指令形式進入現有薪資流程，由薪資同事批核；薪資計算完全沒有改動。 |
| 12 | 通知 IT、主管、薪資 | 規則 | 寫入紀錄並標明「模擬，未寄出」。 |
| 13 | 核對 HRIS 和薪資是否一致 | 規則 | 按需要逐欄比較；有差異只報告，不會自行修改。 |
