# BLE 工具組

| 檔案 | 用途 |
|------|------|
| `ble_web/` | **藍牙配對與讀寫網頁伺服器**：跨系統掃描、連線、配對、瀏覽 GATT，並選擇特徵值讀寫/訂閱通知 |
| `ble_multi_channel_classifier.py` | 多 HCI 介面同時接收 BLE 廣播，依通道 37/38/39 與內容分類 |
| `ble-scanner.py` | 原始的 PyBluez HCI 掃描範例 (Python 2) |

## 藍牙網頁伺服器 `ble_web`

```bash
pip install -r requirements.txt

python3 -m ble_web                      # 真實藍牙，自動偵測作業系統的藍牙堆疊
python3 -m ble_web --backend mock       # 模擬裝置，不需藍牙硬體
python3 -m ble_web --backend mock --mock-system corebluetooth   # 模擬 macOS 的配對規則
```

開啟 <http://127.0.0.1:8080/>：

1. **掃描** → 從清單選擇裝置
2. **連線** → 顯示 GATT 服務與特徵值
3. **配對 / 解除配對**（依系統而定，見下表）
4. 點選特徵值 → **讀取**、**寫入**（HEX / UTF-8 / Base64，可選 Write Request 或 Write Command）、**訂閱通知**
5. 通知與連線事件透過 WebSocket 即時顯示在事件紀錄

### 支援的藍牙系統與配對方式

| 系統 | 藍牙堆疊 | 配對 | 解除配對 |
|------|----------|------|----------|
| Linux | BlueZ (D-Bus) | 明確呼叫 `Pair`（Just Works；passkey 需先 `bluetoothctl agent on`） | ✓ |
| Windows | WinRT | WinRT 配對流程（confirm-only） | ✓ |
| macOS / iOS | CoreBluetooth | 無配對 API：讀取加密特徵值時由系統跳出配對視窗 | ✗（至系統設定移除） |
| Android | python-for-android | `createBond()` | ✗ |

系統偵測與配對策略位於 `ble_web/platforms.py`（`detect_system()`、`ExplicitPairing`、`ImplicitPairing`）。

### REST API

| 方法 | 路徑 | 說明 |
|------|------|------|
| GET | `/api/system` | 主機藍牙系統與配對能力 |
| GET | `/api/devices` | 已知裝置 |
| POST | `/api/scan` `{"timeout": 5}` | 掃描 |
| POST | `/api/devices/{addr}/connect` · `/disconnect` · `/pair` · `/unpair` | 連線與配對 |
| GET | `/api/devices/{addr}/services` | GATT 服務與特徵值（以 handle 識別） |
| GET | `/api/devices/{addr}/chars/{handle}` | 讀取 |
| POST | `/api/devices/{addr}/chars/{handle}` `{"value":"01ff","encoding":"hex","response":true}` | 寫入 |
| POST | `/api/devices/{addr}/chars/{handle}/notify` `{"enable":true}` | 訂閱 / 取消通知 |
| GET | `/ws` | WebSocket 事件串流 |

### 安全性

預設只綁定 `127.0.0.1`。若要讓其他電腦存取，請加上權杖：

```bash
python3 -m ble_web --host 0.0.0.0 --token 我的權杖
# 瀏覽器開啟 http://<主機>:8080/?token=我的權杖
```

### 測試

```bash
python3 -m pytest
```
