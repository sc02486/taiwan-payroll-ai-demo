# Taiwan payroll outsourcing: AI reads, code calculates, people approve

台灣薪資外判示範：AI 讀指令，程式算薪資，人來批核。全部資料均為虛構。

**English.** A working demo of a Taiwan payroll outsourcing month, from client email to closed payroll:

- AI only transcribes client emails and Excel files into instructions. It may not calculate or approve anything.
- Code checks every instruction (people, dates, amounts that must appear in the email, the law). Anything wrong is stopped with the reason; nothing counts until a person approves.
- Python computes every amount with exact decimals: monthly pay, pro-rata joiners and leavers, personal and sick leave, prior-period corrections, allowances, overtime with the tax-free limits, labour, employment and health insurance, pension, withholding tax and the NHI supplementary premium.
- Each run is kept as a fingerprinted version. Closing produces a banded payroll register (CSV, Excel, PDF), bilingual payslips with year to date, bank files (TXT and ISO 20022) and a general ledger journal, all reconciled.
- Client settings are versioned, with effective months, two-person approval and a tamper-evident log. Statutory rules link to official sources.
- More than 1,000 automated tests. Every feature started from test cases worked out from the rules, then a review by a Taiwan payroll expert reviewer.

See `demo/` for the video, the two-page overview (Chinese and English) and the sample register and payslips. `docs/decisions.md` records every special case, how it is handled and why. Not tax or legal advice.

**中文。** 從客戶 email 到入帳的一個月薪資外判流程：AI 只負責抄錄指令；程式逐條核對，有問題即擋下並說明原因；經人工核准才生效。
所有金額由 Python 十進位計算（勞保、健保、勞退、扣繳、二代健保、津貼、加班費免稅額等），每次計薪都保留版本；
入帳一次產出薪資清冊（CSV／Excel／PDF）、中英文薪資單（含年度累計）、銀行轉帳檔與 GL 分錄。示範材料見 `demo/`，各特殊情況的處理方式見 `docs/decisions.md`。

## 開發紀錄 Development notes

台灣 payroll 外判服務 demo（全部為虛構資料）。

## 檔案
- `data/employees.csv`：員工主檔（`termination_date` 離職日，留空 = 仍在職；
  `pension_voluntary_rate` 勞退自提率，用百分比填，例如 `2.5` = 2.5%，留空 = 0，最多 6、一位小數；
  `tax_residency` 居住身份 `resident` / `non_resident`，留空 = 居住者；
  `withholding_method` 扣繳方式 `table` 查扣繳稅額表 / `flat` 5%，留空 = 5%（冇交免稅額申報表）；
  `tax_dependants` 配偶及受扶養親屬人數，查表一定要填；
  `nhi_dependants` 健保眷屬人數，留空 = 0，超過 3 人按 3 人收）
- `data/insured_salary.csv`：投保薪資（月薪資總額）紀錄（`employee_id, effective_from, insured_wage, source, note`）。
  入帳時自動寫入：未有紀錄嘅員工按月薪記一行（`hire` 到職 / `opening` 上線）；2 月、8 月入帳時定期檢討（`review`）。
  HR 可以自己加 `manual` 行（生效日一定係每月 1 日），人手紀錄優先過檢討結果
- `data/attendance_YYYY-MM.csv`：當月出勤輸入表，每次請假一行
  （`employee_id, leave_date, leave_type, days, note`；`leave_type` = `personal` 事假 / `sick` 病假；`days` = 1 或 0.5）
- `data/leave_history.csv`：員工請假紀錄（每月 `--close` 入帳時自動寫入；
  上線前已請的病假用 `source = opening` 的「期初」行輸入，寫日期同日數）
- `data/payments_YYYY-MM.csv`：當月付款指令表（`employee_id, pay_item, amount, note`，可選 `relates_to`；
  可用項目由設定檔 `input = payment_instruction` 決定：`BONUS` 獎金、`BACK_PAY` 補發、`OFFSET_BALANCE` 扣回待扣餘額；
  金額可以係負數但唔可以係 0；`OFFSET_BALANCE` 一定係負數；
  收入項目負數（扣回已發工資）note 要寫「員工同意」（勞基法第 22 條），應稅項目仲要填 `relates_to`（原本發放嘅計薪月份 YYYY-MM）：
  扣繳明細列出係同年度定係要更正邊年扣繳憑單；追回二代健保獎金會重算嗰年，6 個月內扣嘅補充保費自動退；
  追回唔減今個月扣繳同月薪資總額（定期檢討計返原本月份）；之前月份扣過同一筆就停，除非 note 寫「非重複」；
  同一員工、同一項目、同一金額出現多過一次會停低，除非每行 note 寫明唔同原因）
- `data/outstanding_balances.csv`：待扣餘額紀錄（負數實發，`--close` 入帳時自動寫入）
- `data/leave_adjustments_YYYY-MM.csv`：當月前期調整輸入表（遲報、取消或更正已入帳月份的請假）
  （`employee_id, leave_date, leave_type, old_days, new_days, note`；`leave_date` 寫原本日期；
  `old_days` = 紀錄上而家嘅日數（遲報填 0），`new_days` = 更正後日數（取消填 0））
- 入帳時自動寫入（唔使手改）：
  - `data/snapshots/payroll_YYYY-MM.csv`：入帳快照（當時已發）
  - `data/leave_adjustment_log.csv`：已入帳的請假更正
  - `data/prior_adjustments.csv`：已補發／扣回的前期調整明細
  - `data/prior_insurance_adjustments.csv`：已退回／補扣的前期保費調整明細
- `config/client_demo.json`：客戶設定（薪資項目、捨入規則、月中到職／離職規則、請假扣薪規則、公司行事曆）
- `config/statutory/tw_labor_insurance.json`：勞保、就保、職災、墊償基金、勞退法定費率同分級表（所有客戶共用，按生效日；
  2026 年用 115 年表、2027 年用 116 年表，附勞保局官方來源）
- `config/statutory/insurable_wage_categories.json`：投保薪資項目參考表（邊類薪資項目計唔計月薪資總額，附勞保局行政解釋）；
  只係俾人填分類表 `insured` 時參考，程式唔讀
- 客戶設定 `pay_item_classification`：每個薪資項目一行，三格：`insured`（計唔計勞健保級距，勞保同健保共用）、
  `withholding`（NOT_TAXABLE 非應稅／MONTHLY 應稅經常性／NON_MONTHLY 應稅非經常性；應稅 = 計入二代健保僱主薪資總額）、
  `nhi_employee_bonus`（二代健保僱員累計獎金）；漏填會停低。
  同法規矛盾（例如計入級距又當二代獎金、非應稅卻計二代）會停低，除非填 `exception_reason` 寫明客戶例外原因（每次計薪列出）
- `data/employment_periods.csv`（可選）：任職期間表，一個員工編號可以有幾段任職（再入職）：
  `employee_id, hire_date, termination_date（留空 = 在職）, termination_reason, seniority（留空/auto、merge、separate）, seniority_note`。
  有呢個檔嘅員工就只用呢度嘅日子，員工主檔到職／離職日要等於最後一段；冇呢個檔就照舊用員工主檔。
- 員工主檔可選欄 `national_id_hash`：身份證號碼嘅加密指紋（客戶密鑰 `PAYROLL_ID_KEY`，
  用 `python -m payroll.employment <證號>` 產生），系統唔存真證號；兩個編號同一指紋會停低，要客戶合併編號。
- `config/statutory/tw_health_insurance.json`：健保投保金額分級表、費率同負擔比率、二代健保補充保險費率（附官方來源）
- `config/calendars/client_demo_YYYY.csv`：公司行事曆，每年一個檔，只列例外日子
  （`date, type, name`；`type` = `holiday` 放假 / `workday` 週休日補班）。
  demo 客戶用行政院人事行政總處辦公日曆表 114–116 年（2025–2027）：
  https://www.dgpa.gov.tw/information?uid=30&pid=12982 ，資料檔 https://data.gov.tw/dataset/14718 ；
  另加 2025-05-01 勞動節（私人公司按勞基法第 37 條放假，政府機關嗰年照常上班）
- 客戶設定 `bank_file`：銀行轉帳檔。`formats` 揀 `txt`（銀行定長格式，欄位、闊度、編碼、行尾喺 `txt` 設定；
  N 數字靠右補 0、X 文字靠左補空格，闊度按編碼後 bytes 計）同／或 `iso20022`（pain.001.001.09 XML）；`company` 係付款公司名、
  統一編號、付款帳號。員工銀行帳號格式 `銀行代碼3位-分行代碼4位-帳號1至16位`。每次計薪（試算同入帳）都會出
  `output/bank_YYYY-MM.txt`、`.xml` 同 `bank_summary_YYYY-MM.csv`（入檔／未入檔原因、帳號改動、筆數、總額、SHA-256 指紋）。
- 客戶設定 `gl`：GL 分錄（通用標準版，每個客戶可以改）：`accounts` 會計科目（`cost_centre: true` 按成本中心分行）、
  `items` 薪資項目對照科目、`employer` 雇主負擔費用／應付科目、`net_pay` 應付薪資／應收員工款、`default_cost_centre`、
  可選 `cost_centres` 清單、`columns` 欄位次序。每次計薪都出 `output/gl_journal_YYYY-MM.csv`（冇員工個人資料，借貸一定平衡）。
- 員工主檔可選欄 `cost_centre`：成本中心（空白 = `gl.default_cost_centre`）。
- `config/history/<範圍>/`：設定版本（`vNNNN/` 每個版本嘅完整檔案副本，批咗就唔改得）同修改紀錄 `log.jsonl`
  （每個提交／批／拒絕一行，記時間、人、指示來源、原因、生效月份、檔案指紋，每行連住上一行指紋，被改過會停低）。
  兩個範圍：客戶（`client_demo`：客戶設定＋行事曆）同法定（`statutory`：法定費率表，所有客戶共用）。
  `config/` 入面嘅檔案係「工作檔」：改完要提交同審批（審批人唔可以係修改人）。計薪用「生效月份 ≤ 計薪月份」嘅已批版本入面
  生效月份最遲嗰個（同一月份用最遲批嗰個）；工作檔有未提交改動就停低（等緊審批嘅提交唔阻計薪，亦唔會用）。入帳會記入修改紀錄。用咗嘅版本副本存喺 `output/config_used_YYYY-MM/`，
  入帳快照記低版本號。
- `payroll/calculate.py`：計算程式；`payroll/leave.py`：請假紀錄同病假年度上限；
  `payroll/payments.py`：付款指令同待扣餘額；`payroll/adjustments.py`：前期調整；
  `payroll/work_calendar.py`：公司行事曆（請假日要係工作日）
- `tests/`：測試
- `output/`（CSV，UTF-8 BOM，Excel 可直接開）：
  - `payroll_register_YYYY-MM.csv`：薪資表
  - `outstanding_balances_YYYY-MM.csv`：待扣餘額報告（計完今個月之後每人仲欠幾多）
  - `insured_wage_review_YYYY-MM.csv`：投保薪資定期檢討報告（2 月、8 月）
  - `prior_adjustments_YYYY-MM.csv`：前期調整明細（邊個月份、邊個項目、已扣幾多、更正後幾多、補發或扣回幾多）
  - `payslips_YYYY-MM/<員工編號>.pdf`：工資明細（中英並列，一人一份；試算有「試算 DRAFT」水印；銀行帳號只顯示最後 4 位）
  - `versions_YYYY-MM/vNNNN_試算|入帳/`：每次計薪嘅工資明細、轉帳檔、GL 副本（舊版本全部保留）；`log.csv` 版本紀錄（連鎖指紋；`python -m payroll.run_versions sent|history` 記錄交俾客戶／列出紀錄）
- `fonts/`：工資明細內嵌字型（思源黑體 Noto Sans TC，SIL Open Font License）
- `payroll/payslip.py`：工資明細 PDF；`payroll/run_versions.py`：檔案版本同紀錄
- `data/salary_changes.csv`（可選）：調薪紀錄 `employee_id, effective_from（YYYY-MM 由月頭起，或者 YYYY-MM-DD 月中起）, monthly_salary, note`；
  由生效日起用新月薪，之前（包括前期調整重算）照用舊月薪；冇紀錄就用員工主檔月薪。
  月中調薪用 30 日制：舊月薪 ÷ 30 × 舊月薪日數 + 新月薪 ÷ 30 ×（當月計薪日數 − 舊月薪日數）；請假扣款用請假嗰日嘅月薪。
- `data/allowances.csv`（可選）：固定津貼 `employee_id, pay_item（DUTY_ALLOW／TRANSPORT_ALLOW／MEAL）, amount, effective_from（YYYY-MM）, note`；
  用計薪月份或之前最遲嗰行，填 0 停發；`payroll/allowances.py` 計津貼、加班費同免稅部分。
- `data/overtime_YYYY-MM.csv`（可選）：加班 `employee_id, date, type（weekday 平日／rest_day 休息日）, hours（0.5 為單位）, note`。
- AI 讀客戶 email／Excel 指令（`payroll/instructions.py`）：
  - `inbox/`：將客戶 email（.eml）放入去；`data/inbox_archive/`：原封不動存底（`日期_指紋.eml`）同 `log.csv`（連鎖指紋）。
  - `data/instructions/log.csv`：每條指令嘅提取、批准、拒絕紀錄（連鎖指紋）；`pending.csv`：等審批清單（Excel 可開）。
  - 客戶設定 `ai_instructions.allowed_senders`：登記咗嘅客戶寄件地址，其他人寄嚟只存底唔讀。

- `payroll/register_report.py`：薪資清冊 Excel（`output/payroll_register_YYYY-MM.xlsx`，分段、成本中心小計、應稅／免稅工作表）同 PDF（橫向 A4）。
- `payroll/ytd.py`：糧單年度累計（按出糧日年度，已入帳月份 + 今次）。

## 計算規則（demo 客戶）
- 月中到職／離職：月薪 ÷ 30 × 在職日數（含頭尾）；整月在職給全額月薪。
- 2 月：`short_month_treatment` 決定當 30 日計或照實際日數；做到 2 月最後一日離職當全月。
- 事假：每日扣 月薪 ÷ 30（全日）。
- 普通病假：病假年度內累計 30 日以內半薪（每日扣 月薪 ÷ 30 × 0.5）；超過 30 日部分不給工資（每日扣 月薪 ÷ 30）；
  跨過 30 日嗰日拆開計。register 分「半薪」同「無薪」兩組欄位。
- 病假年度：`leave.sick_leave.year_basis` = `hire_anniversary`（按到職週年，demo 客戶）或 `calendar_year`（按曆年）。
- 每項扣款各自四捨五入到元。
- 計薪月份之前已離職的員工：當月有付款指令就照計（本薪 0），備註「離職後付款」；冇就唔計。
  已離職員工當月有請假紀錄 = 資料錯誤，程式停低。
- 實發為負數：照樣列喺薪資表，備註「負數實發，記入待扣餘額」；入帳時記入待扣餘額，唔會自動扣回。
  客戶要求扣回時用付款指令 `OFFSET_BALANCE`；扣回金額不可多過待扣餘額，扣回後實發不可為負數。
- 實發 0 元照列喺薪資表（將來銀行轉帳檔唔會出）。
- 到職日喺計薪月份之後的員工唔計（當月有請假或付款指令就停低）。
- 前期調整：已入帳月份唔改；按更正後請假紀錄重算該月同之後已入帳月份（病假年度累計會變），
  用嗰個月入帳時的月薪，同「快照 + 之前已做的前期調整」比較，差額喺當月「前期調整」欄補發（+）或扣回（-），
  備註寫明調整月份。扣回令實發變負數，照樣記入待扣餘額。
  重算舊月份用嗰個月入帳時存低的設定檔（`data/snapshots/config_YYYY-MM.json`），唔受之後改規則影響。
  前期調整只處理請假；上線前的期初病假日數要直接改 `data/leave_history.csv`。
- 公司行事曆：請假（事假、病假，包括半日）只可以喺工作日。工作日 = 唔係每週休息日（`calendar.weekly_days_off`）
  又唔係行事曆 `holiday`，或者行事曆列明 `workday`。出勤表同前期調整（`new_days` 大於 0）都會檢查，
  所有唔啱嘅日期一次過列出，程式停低等客戶更正。取消請假（`new_days` = 0）同期初紀錄唔檢查。
  假期上嘅請假要改半日 = 取消成日（`new_days` = 0），真正請假嗰日另加一行。
  需要用到嘅年份冇行事曆檔就停低。月中到職／離職照舊按日曆日計，唔受行事曆影響。
- 勞保、就保、職災、墊償基金、勞退：
  - 每月用該月 1 日生效嘅費率同分級表；投保薪資（月薪資總額）分別對勞保、職災、勞退分級表。
  - 員工自付：勞保 = 勞保投保薪資 × 普通事故費率 × 20%；就保 = × 1% × 20%；勞退自提 = 月提繳工資 × 自提率。喺實發扣除。
  - 雇主負擔（另列，唔影響實發）：勞保 70%、就保 70%、職災（客戶行業別費率 + 上下班費率，demo 第 45 類 0.15%）、
    墊償基金（勞保投保薪資 × 0.025%）、勞退 6%。
  - 唔足月：每月一律當 30 日，由到職日計到離職日（日子最多計到 30）；2/28 離職計 28 日（同薪資唔同）。
    每項：金額 × 日數 ÷ 30，小數第 5 位以下捨去，再四捨五入到元；大於 0 但少過 1 元當 1 元。
  - 離職後付款嘅員工唔計保費。請假唔影響當月保費。
  - 定期檢討：2 月、8 月入帳時，用之前三個月（11–1 月、5–7 月）實際發放、計入月薪資總額嘅項目平均（四捨五入到元），
    3/1、9/1 生效；只喺任何一個分級表級距有變先記錄。到職當月唔足月、到職前、系統上線前嘅月份唔計；有在職但 0 收入嘅月份當 0 計。
    事假、病假扣款要唔要扣，每個客戶喺 `social_insurance.leave_in_review_average` 確認（demo：事假扣、病假唔扣）。
    每個啟用嘅收入／付款項目都要對應投保薪資項目總表類別，對唔到或者要人手判斷就停低。
    試算會出 `output/insured_wage_review_YYYY-MM.csv` 檢討報告，入帳先儲存。
    調薪唔特別處理，一律等 2／8 月用三個月平均。之後用前期調整更正（例如取消）嘅請假，會撥返原本月份再計平均。
  - 前期保費調整：入帳後先輸入或更正到職日、離職日或投保薪資，程式會用最新資料重算已入帳月份嘅保費，
    同當時已計比較：員工多扣嘅喺當月扣款欄「前期保費調整」以負數退返（少扣就正數補扣；保費退款唔係薪資，應發合計唔變），
    雇主差額另列「雇主前期保費調整」。勞退自提率用返該月入帳時嘅自提率，之後改自提率唔追溯。
    入帳後先補登嘅新人，保費由到職日計，投保薪資紀錄記「到職」。員工主檔改到職日，到職紀錄自動跟住改。
    有調整但唔喺當月薪資表（例如到職日改到之後）、或者已扣保費嘅員工喺主檔被刪除，程式會停低。
    已離職員工都會出現喺當月薪資表收退款。明細：`output/prior_insurance_adjustments_YYYY-MM.csv`；
    入帳時記入 `data/prior_insurance_adjustments.csv`（唔會重複退）。薪金本身多發／少發仍然用付款指令人手處理。
- 全民健保（健保署 115 年投保金額分級表同負擔金額表(三)，`config/statutory/tw_health_insurance.json`）：
  - 按月收：月底最後一日仍在職就收全月（月中到職都收全月）；月中離職當月唔收；離職後付款唔收。
  - 投保金額：同勞保一樣嘅月薪資總額（投保薪資紀錄，冇就用月薪）對健保分級表（上限 313,000）。
  - 員工自付 = 四捨五入（投保金額 × 5.17% × 30%）× (1 + 眷屬人數，最多 3 人)；
    雇主負擔 = 四捨五入（投保金額 × 5.17% × 60% × 1.56）。已同官方表逐格核對。
  - 前期保費調整都包健保（用返該月入帳時嘅眷屬人數）；未有健保欄嘅舊快照唔重算健保。
  - 未有該年度健保表（116 年）就停低。
- 固定津貼（職務加給、交通津貼、伙食津貼）：同本薪一樣 ÷ 30 × 在職日數，每項各自捨入；日薪 =（月薪 + 津貼）÷ 30。
- 加班費：時薪 =（月薪 + 津貼）÷ 240；每日頭 2 小時 × 4/3，之後 × 5/3；平日最多 4 小時、休息日最多 8 小時；全月捨入一次。
  國定假日、例假日加班暫時停低要人手。
- 免稅：伙食津貼每月 3,000 以內（扣除請假應佔部分）免稅；每月頭 46 小時加班費免稅（設定可改 54）；
  超出部分做「應稅」項目。免稅部分照計勞健保級距，但唔計扣繳同雇主二代健保。
- 二代健保補充保費（2.11%，四捨五入到元，客戶設定 `nhi_supplementary`）：
  - 個人：分類「二代健保僱員獎金」嘅項目（demo：年終獎金），同一曆年（按出糧日）已入帳月份累計 + 今次，
    超過當月健保投保金額 4 倍嘅部分收 2.11%，發放時喺實發扣（扣項「二代健保補充保費」）。
    同一次出糧幾筆獎金當一筆；負數唔計；補發工資唔係獎金；單次超過 1,000 萬嘅部分唔收。
    離職後（或者離職當月冇健保）用最後一個有收健保月份記低嘅投保金額（冇紀錄就用離職月份分級表，都冇就停低）。
  - 雇主：每月薪資總額（分類「二代健保僱主薪資總額」嘅項目，扣請假；唔計保費退款，包括離職後付款）
    減當月有收健保員工嘅投保金額總額，正數 × 2.11%（費率跟出糧日）。唔影響員工實發。
    入帳後補到職／離職日唔會重算雇主補充保費，等健保署帳單人手調整。
  - 明細：`output/nhi_supplementary_YYYY-MM.csv`；入帳快照記低每月獎金同補充保費，計下個月累計。
- 薪資所得扣繳（財政部 115 年度扣繳稅額表，`config/statutory/tw_withholding.json`，附官方來源）：
  - 按出糧日所屬年度（客戶設定 `withholding.pay_date`，demo 當月月尾）；未有該年度扣繳稅額表就停低。
  - 每個薪資項目嘅扣繳類別（`pay_item_classification`）：按月薪資（本薪、津貼、應稅加班費、應稅伙食費）／非每月薪資（獎金、補發、前期請假調整）／唔係所得。
  - 按月薪資 = 按月項目 − 當月請假扣款 − 勞退自提（勞退條例第 14 條）；勞保、就保自付額唔扣。
  - 居住者：5% 或查表（超出表就用表嘅公式）；每月應扣 2,000 以下免扣。
    非每月薪資：同一次出糧加埋，達起扣點（115 年 90,501）扣 5%。
  - 非居住者：當月全部薪資加埋，≤ 基本工資 1.5 倍（115 年 44,250）扣 6%，否則 18%，冇免扣額。
  - 5%、6%、18% 同公式計：元以下無條件捨去（客戶設定）。
  - 勞退自提唔計稅：前期保費調整補扣嘅自提喺當月一併扣走。扣錢嘅前期請假調整唔會抵銷獎金。
  - 實發負數嗰個月所得稅照扣（公司先墊繳，計入待扣餘額，備註標出）。
  - 繳稅期限：居住者出糧日下個月 10 日；非居住者出糧日起 10 日內。
  - 明細：`output/withholding_YYYY-MM.csv`（有出糧日同繳稅期限）；入帳快照記低每月扣繳，留年度扣繳憑單用。
- 較後月份已入帳，就唔可以再 `--close` 較早月份（試算照得）；舊月份有錯請喺當月用前期調整。

## 執行

先裝套件：

```bash
pip install -r requirements.txt
```


設定管理（`python -m payroll.config_versions ...`）：

```bash
python -m payroll.config_versions propose --by Claude --source 客戶 --reference "12/10 email" --reason "事假扣薪改半薪" --effective 2027-01
```

```bash
python -m payroll.config_versions approve --by 用戶
```

- `--scope statutory` 改法定費率表；`--effective` 唔填 = 下一個未入帳月份（冇入帳月份就由最初）；已入帳月份唔可以追溯。
- 提交時列出改動對比，同埋用新舊設定試算生效月份嘅影響預覽（`output/config_preview_<範圍>_vN.csv`）；新設定試算出錯就唔可以提交。
- `reject --by 用戶 --reason ...` 拒絕（工作檔還原）；`checkout --month YYYY-MM` 將某月份適用嘅版本放返入工作檔（改較早月份用）；
  `history` 列出修改紀錄；`diff v1 v3` 對比兩個版本。
- 批嘅時候，如果有生效月份較遲嘅版本冇包括今次改動會停低：要先為較遲月份提交包括今次改動嘅版本。
AI 讀 email 指令（要 `ANTHROPIC_API_KEY`；AI 只係讀，唔計金額，每條都要人批先寫入）：

```bash
python -m payroll.instructions ingest
```

```bash
python -m payroll.instructions list
```

```bash
python -m payroll.instructions approve --id 3 --by 用戶
```

```bash
python -m payroll.instructions reject --id 4 --by 用戶 --reason "客戶取消"
```

- 有提示（可能重複、同月同項目已有付款、減薪、離職後已入帳等）要加 `--confirm-duplicate` 先批得；有問題嘅指令唔批得，要拒絕再叫客戶更正。
- 離職 3 個月內再入職：批嘅時候要加 `--seniority merge`（合併年資）或者 `separate`（分開），同 `--seniority-note "原因"`。
- AI 讀唔到（網絡、拒絕等）：email 照存檔，但留喺 `inbox/`，下次 `ingest` 再讀。
- 審批人唔可以係 Claude（四眼原則）。

```bash
python -m payroll.calculate --period 2026-12           # 試算，自動讀 data/attendance_2026-12.csv
python -m payroll.calculate --period 2026-12 --close   # 確認入帳：存快照、請假紀錄、前期調整同待扣餘額
python -m pytest
```
