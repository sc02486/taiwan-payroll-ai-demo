# LinkedIn 帖文草稿

## 繁中

做台灣薪資外判，最花時間的不是計算，而是把客戶 email 裡的請假、獎金、離職抄進系統，再逐項對照勞保、健保、二代健保和扣繳規則。

我用真程式行了一個月的流程（資料全部虛構）：
・兩封客戶來信，10 條指令：AI 只負責抄錄，不准算任何金額
・程式逐條核對，3 條被擋下並說明原因（經 email 寄來的加班、主檔沒有的人、系統不計的特休）
・漏報上月病假：已入帳月份不改，自動轉做本月前期調整
・加班 48 小時：46 小時內免稅，超出部分轉應稅並標示
・客戶可以無限次修改、無限次試算，每個版本都保留
・入帳一次產出專業薪資清冊（Excel＋PDF）、中英文糧單（含年度累計）、銀行轉帳檔、會計分錄，全部對得上
・1059 個自動測試；每條法規附官方來源，每條指令要人批准才生效

示範影片、互動網頁和兩頁簡介在下面。還有不少特殊情況未處理（例如特殊投保身分、116 年稅額表），歡迎做薪資的朋友指教。

[互動示範連結]

#Payroll #台灣薪資 #AI #HRTech

## English

In Taiwan payroll outsourcing, the slow part isn't the maths. It's copying leave, bonuses and leavers out of client emails, then checking each one against labour insurance, health insurance, supplementary premium and withholding rules.

I ran one full month through the real program (all data fictional):
• Two client emails, 10 instructions. AI only transcribes; it may not calculate any amount
• Code checks each one; 3 are stopped with the reason (overtime sent by email, an unknown person, annual leave the system doesn't pay)
• Last month's sick day reported late: the closed month stays as is, this month carries a prior-period adjustment
• 48 overtime hours: 46 tax-free, the rest taxable and flagged
• The client can change and re-run as often as needed; every version is kept
• Closing produces a professional register (Excel + PDF), bilingual payslips with year to date, bank files and the ledger, all reconciled
• 1059 automated tests; every legal rule links to an official source, and nothing counts until a person approves

Video, interactive demo and a two-page overview below. Plenty of edge cases are still on the list. Feedback from payroll people very welcome.

[interactive demo link]

#Payroll #Taiwan #AI #HRTech
