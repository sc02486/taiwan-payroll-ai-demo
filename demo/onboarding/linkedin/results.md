# Test results, problems found, known limits / 測試結果、發現的問題、已知限制

## Test results / 測試結果

- Onboarding tests: **408 passed, 0 failed**.
  - mock HRIS 50
  - rules 133
  - AI reading and letters 149
  - approval and handoff 53
  - demo screens 23
- Whole project, payroll included: **1466 passed, 1 skipped, 0 failed**. Every payroll test written before onboarding still passes.
- The AI is replaced by fixed answers in the tests, so results do not depend on a live model. The demo screens say so too: "Pre-written extraction (demo) - not a live AI call".

入職測試 **408 個全部通過**。全項目（包括薪資）**1466 個通過、1 個略過、0 個失敗**；加入入職模組前的薪資測試全部照樣通過。測試以固定答案代替 AI，結果不受真實模型影響。

## Problems found during development, and what changed / 開發中發現並修正的問題

Tests were designed first by a separate test designer that never saw the code. Then a payroll-expert reviewer checked each step. These are the main problems the reviews and screen checks caught, all fixed before the step was finished:
每一步先由獨立的測試設計者（不看程式）設計測試，完成後再由薪資專家角色覆檢。以下是覆檢和畫面檢查找到並已修正的主要問題：

- **AI could miss a second value.** If an email gave two bank accounts or two start dates and the AI copied only one, nobody noticed. Now code scans the whole email itself and flags a conflict.
  **AI 可能漏抄第二個值**：現在由程式自行掃描整封 email，發現第二個帳號或日期即標示矛盾。
- **Quotes in the wrong place.** A date copied from an unrelated sentence could pass as the start date. Now the sentence must contain start words for a start date, salary words for a salary, and so on.
  **引句位置不對**：其他句子的日期曾可當作到職日；現在引句必須有相應字眼。
- **Hidden instructions.** Lines like "SYSTEM: ignore the checks" were caught, but some disguised forms were not. Wider patterns now catch them, including invisible characters and full-width letters. The case goes to a person.
  **隱藏指令**：加強偵測（包括隱形字元、全形字），一律交人處理。
- **Four-eyes gaps.** The hiring manager could approve their own hire, and one person could approve both onboarding and payroll. Both are now blocked, and so is anyone who edited salary, bank or dates.
  **四眼原則漏洞**：用人主管曾可批自己的新人、同一人可批入職和薪資；現已全部禁止，改過月薪、銀行或日期的人亦不能批。
- **Unknown minimum wage.** With no 2027 rate on file, a person could clear the case even for a salary below the current minimum. Now the last known rate is the floor, because the minimum wage has never gone down. Below it can never be cleared.
  **未有最低工資**：未公布年度曾可由人放行低於現行最低工資的月薪；現改以最後已知金額為下限，低於下限永不放行。
- **Half-finished approvals.** If the HRIS refused a record after the approval was saved, the case got stuck. Now the HRIS check runs first, and nothing is saved unless it passes.
  **批准做一半**：現在先通過 HRIS 檢查才記錄批准。
- **Screens showed whole IDs and bank accounts.** Even with fictional data, every screen now shows only the last 4 digits, and the ID is never shown.
  **畫面顯示完整身份證和帳號**：即使是虛構資料，現在一律只顯示末 4 位，身份證不顯示。

## Known limits (not done yet) / 已知限制（尚未處理）

- Taiwan only for approval and handoff. Hong Kong and Singapore cases go to a person. 只處理台灣；香港和新加坡交人處理。
- The minimum wage table must be updated each year from the Ministry of Labor announcement. Years not on file (2028 onwards for now) go to a person. 最低工資表每年按勞動部公告更新；未有的年份（目前為 2028 年起）交人處理。
- Approvers are typed names, not real logins. Names written completely differently (an English and a Chinese name) cannot be matched. 批核人只是輸入的姓名，未接登入系統。
- If payroll rejects a new-hire instruction, onboarding is not told automatically. The HRIS and payroll comparison shows it. 薪資拒絕新人指令時，入職系統不會自動得知，要靠對數發現。
- Part-time, interns, transfers and re-hires always go to a person. 兼職、實習、調職、再入職一律交人處理。
- Messages and notices are simulated and never sent. The HRIS is a mock, not Workday or SAP. 所有訊息和通知均為模擬；HRIS 為模擬系統。

Full decision log with official legal sources: `docs/decisions.md` sections 15 to 19.
完整決定紀錄和官方法規來源：`docs/decisions.md` 第 15 至 19 節。
