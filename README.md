# Chunky Guard

[![CI](https://github.com/n1lsqn/chunky-guard/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/n1lsqn/chunky-guard/actions/workflows/ci.yml?query=branch%3Amain)
[![Minecraft 実機検証 1.20.1](https://img.shields.io/badge/Minecraft_tested-1.20.1-5e9c3b)](#9-対応環境と既知の制約)

Minecraft サーバーの [Chunky](https://github.com/pop4959/Chunky) によるチャンク事前生成を、ホストマシン（Proxmox VE）および Minecraft コンテナ・サーバー内部の負荷状況に応じて自動的に一時停止（`chunky pause`）・再開（`chunky continue`）するシステムです。

---

## 1. アーキテクチャ

```text
systemd timer (30秒間隔: chunky-guard.timer)
   └─▶ chunky-guard.service (oneshot)
         └─▶ python3 -m chunky_guard.cli tick
               ├─▶ ホスト負荷収集 (/proc/stat, /proc/meminfo, statvfs)
               ├─▶ コンテナ負荷収集 (docker inspect + cgroup v2 cpu.stat / memory.current)
               ├─▶ Source RCON (TCP 127.0.0.1:25576, 外部 .env から認証取得)
               │     ├─ list            (オンラインプレイヤー数)
               │     ├─ forge tps / tps (TPS / MSPT; spark 導入時は spark tps を優先)
               │     └─ chunky progress (生成状況・進捗)
               ├─▶ Chunky 保存タスク確認 (data/config/chunky/tasks/**/*.properties)
               ├─▶ 閾値・ヒステリシス・連続判定・クールダウン評価 (evaluator.py)
               └─▶ 状態永続化 (/var/lib/chunky-guard/state.json, flock排他)
                     └─ 必要時のみ RCON で chunky pause / chunky continue を送信
```

- **常駐デーモン・外部 DB なし**: Python 3 標準ライブラリのみを使用し、`systemd timer` で 30 秒ごとに 1 回実行されます。
- **ホスト + ゲスト両考慮**: Proxmox ホスト全体の CPU/メモリ/iowait/ディスク空き容量と、Docker コンテナの cgroup v2 リソース制限の両方を評価します。

---

## 2. インストール方法

Linux ホスト、Python 3.10 以降、Chunky と RCON が有効な Minecraft サーバーが必要です。Docker のメトリクス収集には cgroup v2 を使用します。

1. リポジトリを `/opt/chunky-guard` に配置し、`config.example.json` を `config.json` にコピーします。ホスト側のワールド・タスク・ログのパス、RCON の接続先、Docker コンテナ名を環境に合わせて編集します。
2. CLI ラッパーへ実行権限と PATH シンボリックリンクを作成します：
   ```bash
   chmod +x /opt/chunky-guard/bin/chunky-guard
   ln -sf /opt/chunky-guard/bin/chunky-guard /usr/local/bin/chunky-guard
   ```
3. RCON パスワードを外部ファイル（例: `/etc/chunky-guard/rcon.env` の `RCON_PASSWORD`）へ設定します。
4. 設定を検証します：
   ```bash
   chunky-guard validate
   chunky-guard dry-run
   ```
5. systemd ユニットを登録・有効化します：
   ```bash
   cp /opt/chunky-guard/systemd/chunky-guard.* /etc/systemd/system/  # 再配置時
   systemctl daemon-reload
   systemctl enable --now chunky-guard.timer
   ```

*(補足)* ユニット実体は `/etc/systemd/system/chunky-guard.service` および `/etc/systemd/system/chunky-guard.timer` に配置されています。

---

## 3. 設定方法

設定ファイルは `config.json` です（雛形は [`config.example.json`](config.example.json)）。変更後は必ず `chunky-guard validate` で妥当性を確認してください。

### 主な設定項目

| セクション | キー | 説明 | 初期値 |
|---|---|---|---|
| `rcon` | `mode` | `"tcp"` / `"rcon-cli"` / `"mcrcon"` | `"tcp"` |
| `rcon` | `host`, `port`, `timeout_seconds` | RCON 接続先とタイムアウト | `127.0.0.1:25576`, `5.0` |
| `rcon` | `password_env_file`, `password_env_key` | パスワード読込元 `.env` とキー名（平文を JSON に書かない） | `/etc/chunky-guard/rcon.env`, `RCON_PASSWORD` |
| `runtime` | `mode`, `container_name` | `"docker"` または `"local"` | `"docker"`, `"minecraft"` |
| `runtime` | `world_path`, `chunky_tasks_dir` | 空き容量監視対象と Chunky タスク保存先 | `/srv/minecraft/data/world_modded`, `.../tasks` |
| `runtime` | `server_flavor` | `"auto"` / `"arclight"` / `"forge"` / `"neoforge"` / `"fabric"` / `"paper"` | `"auto"` |
| `runtime` | `target_worlds` | 監視対象ディメンション（`["*"]` で MOD ディメンション含む全対象） | `["*"]` |
| `thresholds` | `cpu_resume_max` / `cpu_stop_min` | CPU 再開/停止閾値 (%) | `50.0` / `80.0` |
| `thresholds` | `mem_resume_max` / `mem_stop_min` | メモリ再開/停止閾値 (%) | `70.0` / `85.0` |
| `thresholds` | `tps_resume_min` / `tps_stop_below` | TPS 再開/停止閾値 | `19.8` / `19.0` |
| `thresholds` | `mspt_resume_max` / `mspt_stop_min` | MSPT 再開/停止閾値 (ms) | `25.0` / `45.0` |
| `thresholds` | `iowait_resume_max` / `iowait_stop_min` | I/O 待機率再開/停止閾値 (%) | `5.0` / `15.0` |
| `thresholds` | `storage_free_resume_min` / `storage_free_stop_max` | 空き容量再開/即時停止閾値 (%) | `20.0` / `10.0` |
| `control` | `enabled`, `dry_run` | 自動制御有効化 / Dry Run モード | `true`, `false` |
| `control` | `consecutive_stop_count` / `consecutive_resume_count` | 連続判定回数（停止 / 再開） | `2` / `3` |
| `control` | `cooldown_seconds`, `max_cooldown_seconds`, `flap_window_seconds` | クールダウン秒、再発時最大延長秒、フラップ判定窓 | `120`, `900`, `300` |
| `control` | `max_online_players`, `pause_when_players_online` | 人数上限（`null` で無制限）、プレイヤー接続中停止モード | `null`, `false` |
| `control` | `cpu_scope`, `memory_scope` | `"max"`（ホストとコンテナの厳しい方）/ `"host"` / `"container"` | `"max"`, `"max"` |
| `control` | `log_level` | `DEBUG` / `INFO` / `WARNING` / `ERROR` | `"INFO"` |

---

### Chunky の選択半径を起動時に設定する例

itzg の Minecraft コンテナを使う場合は、Compose の Minecraft サービスに `RCON_CMDS_STARTUP: chunky radius 10000` を設定できます。これは選択半径を設定するコマンドです。生成は Chunky で開始してください。

## 4. 管理コマンド

`/usr/local/bin/chunky-guard` を使用します（`--json` を付けると JSON 出力できます）。

| コマンド | 動作 |
|---|---|
| `chunky-guard status` | 現在の制御状態、負荷メトリクス、Chunky 進捗、評価結果を表示 |
| `chunky-guard enable` | 自動制御を有効化 |
| `chunky-guard disable` | 自動制御を無効化（状態 `DISABLED`、Chunky へはコマンド送信しない） |
| `chunky-guard pause` | 手動一時停止（`chunky pause` を送信し `PAUSED_BY_ADMIN` へ遷移。自動再開されない） |
| `chunky-guard continue` | 手動再開（保存済み未完了タスクがある場合のみ `chunky continue` を送信） |
| `chunky-guard validate` | 設定ファイルと RCON パスワード読込の検証 |
| `chunky-guard dry-run` | 実測値で判定のみ実行（状態更新・RCON 停止/再開コマンドは送信しない） |

> **注意（手動停止の判別）**: Chunky のタスクファイル仕様上、「高負荷による自動停止」と「ゲーム内からの手動 `/chunky pause`」は Chunky 単体では区別できません。管理者が停止・再開する際は原則 `chunky-guard pause` / `chunky-guard continue` を使用してください。なお、ゲーム内等から直接停止されたことを検知した場合も安全側に倒して `PAUSED_BY_ADMIN` として扱い、勝手には再開しません。

---

## 5. 監視方法

- **リアルタイム状態確認**:
  ```bash
  chunky-guard status
  ```
- **タイマー稼働確認**:
  ```bash
  systemctl status chunky-guard.timer
  systemctl list-timers chunky-guard.timer
  ```
- **systemd journal ログ確認**:
  ```bash
  journalctl -u chunky-guard.service -n 50 --no-pager
  journalctl -u chunky-guard.service -f
  ```
  通常時は状態遷移・判定カウンタ変化・エラー発生時のみ `INFO`/`WARNING`/`ERROR` が出力されます（毎回の詳細ログを確認したい場合は `log_level` を `"DEBUG"` に変更してください）。

---

## 6. 閾値の調整方法

1. **実環境のベースライン確認**: `chunky-guard status` でホストおよびコンテナの通常時負荷を確認します。
   - 他コンテナとメモリ・ルートディスクを共有している環境では、ホスト全体メモリやルート空き容量が常に閾値付近になる場合があります。
   - コンテナ内のメモリ使用率のみを基準にしたい場合は `control.memory_scope` を `"container"` に変更できます（ホスト全体保護を優先する場合は `"max"` のまま維持し、ホスト側の容量確保を行ってください）。
2. **フラッピング対策**: 停止と再開が短い周期で繰り返される場合は、`cooldown_seconds`（初期 120 秒）や `consecutive_resume_count`（初期 3 回）を引き上げてください。自動バックオフにより `flap_window_seconds`（300 秒）以内の再発時は最大 `max_cooldown_seconds`（900 秒）まで自動延長されます。
3. **プレイヤー接続時の挙動**:
   - プレイヤー接続中でも余力があれば生成を続けたい場合: `pause_when_players_online: false`（初期値）
   - プレイヤー接続中は常に停止したい場合: `pause_when_players_online: true`
   - N人を超えたら停止したい場合: `max_online_players: N`

---

## 7. 障害時の対応

| 障害・状態 | システムの挙動 | 確認・復旧方法 |
|---|---|---|
| Minecraft サーバー停止 / RCON 接続不能 | 状態を `ERROR` にし、停止不能の旨をログ記録。自動再開を抑止。 | `docker ps` とサーバーログを確認。サーバー復旧後、次の定期実行で自動的に以前の安全な状態（`PAUSED_BY_ADMIN` は維持、`RUNNING`/`PAUSED_BY_LOAD` は負荷確認後に復旧）へ戻ります。 |
| TPS / MSPT 取得失敗 | 正常値として扱わず `ERROR` 状態にし、稼働中なら安全側で `chunky pause` を試みます。 | `chunky-guard status` で `errors` を確認。RCON で `forge tps` / `spark tps` / `tps` が応答するか確認してください。 |
| ストレージ空き容量 `<= 10%` | 連続回数を待たず **即時 `chunky pause`** を送信します。 | ディスク容量を整理し、空き容量が `20%` 以上に回復するまで待機します。 |
| 状態ファイル破損 (`state.json`) | 破損ファイルを `.corrupt.<timestamp>` に退避し、`ERROR` (`state_file_corrupted`) として自動再開を完全抑止します。 | 状況確認後、`chunky-guard pause` または `chunky-guard enable` で明示的に状態をリセットしてください。 |
| 設定ファイル不備 | `ConfigError` で終了コード `2` を返し、誤制御を防ぎます。 | `chunky-guard validate` でエラー箇所を修正してください。 |

---

## 8. アンインストール方法

```bash
systemctl disable --now chunky-guard.timer
rm -f /etc/systemd/system/chunky-guard.service /etc/systemd/system/chunky-guard.timer
systemctl daemon-reload
rm -f /usr/local/bin/chunky-guard
rm -rf /var/lib/chunky-guard
rm -rf /opt/chunky-guard
```

---

## 9. 対応環境と既知の制約

- **実機検証環境**: Minecraft `1.20.1`, Arclight `1.0.6` (Forge `47.3.22` + Spigot/Bukkit 互換), Java 21, Chunky `1.3.146`, Docker / Proxmox VE。
- **TPS/MSPT 取得**: `spark` 導入時は `spark tps` を優先し、未導入時は `forge tps` / `neoforge tps` / Bukkit `tps` + Paper `mspt` へ自動フォールバックします。
- **既存タスクの安全保護**: 本システムは `chunky pause` / `chunky continue` のみを実行し、`chunky start` や `chunky cancel` は実行しません。事前に Chunky でタスクを開始して保存されたタスクが存在する場合のみ制御対象となります。
- **外部からの操作との境界**: ゲーム内コンソールから直接 `/chunky pause` を実行した場合は、同一起動セッション内であれば外部手動停止として検知し `PAUSED_BY_ADMIN` へ移行しますが、明示的識別のため管理コマンド `chunky-guard pause` の利用を推奨します。
- **テスト実施**: 単体テスト (`unittest` 33件) および実機での `validate` / `dry-run` / `status` で検証済みです。高負荷・RCON 障害・再起動復元等のテストは稼働中プレイヤーへの影響を避けるためモックを使用して検証しています。

## 10. テスト

リポジトリのルートで実行します。RCON テストにはローカルのテスト用ソケットを使用します。

```bash
python3 -m unittest discover -s tests -v
```
