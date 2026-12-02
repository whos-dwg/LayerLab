# LayerLab v1.0.0-preview.5

更新至目前工作台版本，接替 v1.0.0-preview.4。此版仍為 Pre-release。

## 變更

- 每次轉換使用獨立工作與驗證結果，避免重跑、失敗或匯出映射覆蓋已驗證成果；結果下載受驗證狀態與檔案完整性保護。
- 嵌入式瀏覽器無法寫入檔案時，自動改用瀏覽器下載。錯誤提示顯示摘要，完整細節保留於錯誤區。
- DWS 優先使用閒置 AutoCAD 2026 桌面；無法連線時改啟動本次工作專用的背景 AutoCAD。仍需實際載入、清理及獨立重開驗證，失敗保留已驗證主 DWG。
- 修正自訂逐物件目標、獨立掃描的 Python 尋找順序與 UTF-8 附檔；統一原生 adapter，補強 RGB 與幾何簽章。
- 草稿保留最近 20 份；暫存清理先預覽，再由使用者選取確認。模型傳送前顯示目的地與資料選項。
- 補齊同步鎖、換行相容處理與 GitHub Actions 的 Windows／Linux 測試及公開內容檢查。

## 驗證與限制

候選 ZIP 解壓後 Python 93/93 通過，前端 40/40 通過，原生完整重建 0 警告、0 錯誤，pip check 通過。

沿用此版原生引擎在合成圖面上的 DWG 回讀、逐物件自訂目標、DWS 桌面實際載入及獨立回讀證據；未重跑所有圖面。新增背景 AutoCAD 備援與嵌入式下載已有契約／DOM 回歸，未在本輪完成背景分支的完整 CAD 實檔驗收。模型服務、其他 AutoCAD 版本及任意大型／XREF 圖面不在本次驗收範圍。

原生流程需 Windows、AutoCAD 2026 Update 1.2 以上及 .NET 10 SDK。DWS 僅支援整層映射；手動重用時可能保留來源空層。

## 下載與資料

附件為原始碼 ZIP 與 SHA256SUMS.txt。只公開經檢查的程式、測試、匿名預設標準與合成摘要，不包含公司工具、私人圖面、匯入資料、工作輸出、憑證或內部 Git 歷史。

[安裝與操作](https://github.com/whos-dwg/LayerLab/blob/v1.0.0-preview.5/README.md) · [驗證範圍](https://github.com/whos-dwg/LayerLab/blob/v1.0.0-preview.5/docs/VALIDATION.md) · [隱私檢查](https://github.com/whos-dwg/LayerLab/blob/v1.0.0-preview.5/docs/PRIVACY_REVIEW.md)

MIT License。
