# llm-crush-switcher

**llama.cpp で動かすモデルを、Web パネルや `curl` 1行で切り替える**小さな制御サーバーです。隣で [Crush](https://github.com/charmbracelet/crush) の端末、Web 検索用の MCP サーバー（任意）、埋め込みサーバー（任意）も動かし続けます。すべて tmux 上で動き、落ちたものはウォッチドッグが立て直します。

古い 8GB GPU を2枚（Radeon RX 470 ×2、Vulkan）載せた自宅サーバーで、たくさんのモデルを入れ替えながら使うために作りました。AMD 用の熱保護（任意）を除けば、特定のハードウェアには依存しません。

English: [README.md](README.md)

```
 ブラウザ ──► control_server.py (9000番) ──┬─► tmux "llm"       llama-server  (8080番, OpenAI互換API)
   パネル     /status /models /switch-llm-model├─► tmux "crush"     Crush ──► ttyd (7681番, ブラウザで操作)
                                              ├─► tmux "ddg"       DuckDuckGo MCP  (任意)
              ウォッチドッグ (15秒) ◄──────────├─► tmux "rag-embed" 埋め込みサーバー (任意)
              熱保護           ◄──────────────┘
 Crush ──► http://localhost:8080/v1   (プロバイダの type は "openai-compat"。後述)
```

## 機能

- **モデル切り替え**: リクエスト1つで切り替えます。モデルは素の TOML で、`-hf` のリポジトリ、コンテキスト長、サンプリング、GPU の割り当てを書きます。
- **Web パネル**（制御サーバー自身が配信）: モデル一覧、状態、tokens/s、ブラウザ上の Crush とログの端末。
- **ウォッチドッグ**: `llama-server`、Crush、ttyd、補助サーバーが落ちたら再起動します。
- **温度管理**（AMD GPU）: GPU が高温になったら、まず**その GPU の電力上限を段階的に下げて、同じモデルで作業を続けます**。軽いモデルへの縮退（任意）と、カードが落ちる前の停止（最後の手段）も用意しています。詳しくは[温度管理](#温度管理)を参照してください。
- **モデルごとの埋め込みデバイス**: 大きなモデルが VRAM を使い切るときは、埋め込みサーバーを CPU に逃がせます。
- API の Bearer トークン認証、ブラウザ端末の Basic 認証（どちらも任意）。

## 必要なもの

- Linux、**Python 3.11 以上**（`tomllib` を使用。pip のパッケージは不要）、**tmux**
- ビルド済みの **llama.cpp**（`llama-server`）。Vulkan の例: `cmake -B build -DGGML_VULKAN=ON && cmake --build build -j`
- 任意: [Crush](https://github.com/charmbracelet/crush)、[ttyd](https://github.com/tsl0922/ttyd)（ブラウザ端末）、[uv](https://github.com/astral-sh/uv)（`uvx`。DuckDuckGo MCP 用）

## クイックスタート

```bash
git clone https://github.com/akai-cisco/llm-crush-switcher && cd llm-crush-switcher
cp config.example.toml config.toml      # パスを設定。最初は bind = "127.0.0.1" のまま
cp models.example.toml  models.toml     # 使うモデルだけ残す
python3 control_server.py               # http://127.0.0.1:9000/ を開く
```

パネルでモデルを選んで **Switch** を押します。初回は、モデルのダウンロード（`-hf`）があり、ロードに1〜2分かかります。

パネルを使わない場合:

```bash
curl -s localhost:9000/models
curl -s -X POST localhost:9000/switch-llm-model -d '{"model":"edama-petit-0.1-31b-a3b"}'
curl -s localhost:9000/status          # {"mode":"llm","model":"...","stats":{"gen_tokens_per_sec":...}}
```

`server.auth_token` を設定した場合は、POST に `-H "Authorization: Bearer <token>"` を付けてください。

### サービスとして動かす

```bash
./scripts/install.sh                  # 制御サーバーの systemd ユニット
./scripts/install.sh --gpu-limits     # + AMD GPU の電力上限（/etc/llm-switcher/gpu-limits.conf を編集）
journalctl -u llm-crush-switcher -f
```

`KillMode=control-group` は意図的な設定です。`systemctl restart` で tmux の子プロセスがすべて止まり、`llama-server` が孤立して GPU を掴んだままになることを防ぎます。副作用として、**サービスを再起動すると Crush の会話履歴がリセットされます**。

## Crush との使い方

[`examples/crush.json`](examples/crush.json) のプロバイダを、`~/.config/crush/crush.json` に取り込みます。`models.toml` のモデルのキーごとに、1項目を追加します（`id` は同じ文字列にしてください）。

> **`"type": "openai-compat"` を使ってください。`"openai"` ではありません。**
> `"openai"` だと、Crush は llama.cpp と *Responses API*（`/v1/responses`）で通信します。ツール呼び出しのあとに会話を再送するとき、llama.cpp が必須とする項目を落とすため、続きのリクエストがすべて
> `Bad Request: Cannot determine type of 'item'`
> で失敗します。落ちる形は、`"type":"message"` のない assistant の要素と、`summary` のない `reasoning` の要素です（llama.cpp ビルド 13716 で再現を確認）。
> `openai-compat` は `/v1/chat/completions` を使い、こちらは問題なく動きます。

補足:

- **Crush の中でモデルを選んでも、llama-server は切り替わりません。** 先にパネルか API で切り替え、Crush では同じ id を選んでください。
- 新しい Crush セッションの**最初のリクエストは遅くなります**。Crush は、約12k トークンのシステムプロンプト（ツール、スキル、MCP の定義）を最初に送ります。古い GPU の入力処理は約50 tok/s しかないので、初回は約4分かかります。2回目以降は、llama-server のプロンプトキャッシュが効きます。使わない MCP サーバーやスキルを無効にすると、短くなります。
- `crush.json` の `context_window` は、llama-server に渡した `-c` と同じ値にしてください。上限の手前で Crush が履歴を圧縮します。MCP ツールの検索結果は大きくなりがちです。`request (N tokens) exceeds the available context size` が出たら、`-c` を上げるか（attention の層が少ないモデルなら負担は小さい）、履歴を圧縮してください。
- 私の環境では、Crush の「Thinking」トグルでは、サーバー側の推論（reasoning）は止まりませんでした。制御するには、`args` に `--reasoning off` や `--reasoning-effort low` を指定します。

## 設定

すべてのキーは [`config.example.toml`](config.example.toml) と [`models.example.toml`](models.example.toml) に、コメント付きで書いてあります。よく触るものは次のとおりです。

| 場所 | キー | 意味 |
|---|---|---|
| config `[server]` | `bind`, `auth_token` | 別の PC からパネルを使うなら `0.0.0.0`。**その場合は必ずトークンを設定** |
| config `[llama]` | `common_args`, `default_device_args` | 全モデル共通のフラグ / 既定の GPU 割り当て |
| config `[llama]` | `default_model_on_boot` | サービス起動時に立ち上げるモデル |
| config `[crush]` | `ttyd_credential` | ブラウザ端末の `"user:password"` |
| config `[thermal]` | `gpu_pci`, `stop_c` | `Vulkan0` → PCI アドレス（`lspci`）の対応。強制停止の温度 |
| config `[thermal.power]` | `soft_c`, `base_w`, `min_w` | 電力上限の制御: 開始温度と、GPU ごとの上限の範囲 |
| config `[thermal]` | `fallback_model` | 縮退先の軽いモデル（任意）。空ならモデルは切り替えない |
| models | `args`, `device_args`, `embed_device` | モデルごとの llama-server のフラグ |

実際に実行されるコマンドは、`llama-server` + `common_args` + `--host/--port` + `device_args` + モデルの `args` です。同じフラグが複数あると llama-server は**最後のものを採用**するので、モデル側で `--ubatch-size` などを上書きできます。

## 8GB GPU 2枚で運用して分かったこと（llama.cpp、Vulkan/RADV）

筆者のマシンでの実測値です。出発点として参考にしてください。

- **`-ngl` / `--n-gpu-layers` は、必要な場合を除いて指定しない**でください。指定すると llama.cpp の自動フィットが無効になり、収まらないモデルは、空き VRAM に合わせて調整されず、abort します（マシンがハングすることもあります）。MoE モデルでは、どのエキスパートを CPU に置くかを、自動フィットが決めます。
- 最後の数層が GPU から溢れる場合は、`--fit-target 256`（空けておく MiB。既定は 1024）で全層が GPU に戻ることが多いです（28B Dense で 49/53 → 53/53 層、5.8 → 9.3 tok/s）。
- **MoE モデルは、全パラメータが GPU + RAM に収まる必要があります。** 31B-A3B の Q4_0（17.8GB）は、約3.8GB のエキスパートを CPU に置いて、約33 tok/s でした。28B Dense の3bit 版は、約10 tok/s でした。
- ハイブリッド（Mamba）や、スライディングウィンドウのモデルは、KV キャッシュが小さいので、**128k のコンテキストでも、増えるのは数百MB 程度**です。長くする前に、`curl localhost:8080/v1/models` で `n_ctx_train` を確認してください。古い GPU は、入力処理が遅い（約50 tok/s）ので、キャッシュのない10万トークンのプロンプトは、かなり待たされます。
- **発熱**: CPU / 電源の近くにある GPU が94°C に達してハングしました（センサーが511°C を示し、`amdgpu` のエラーが出て、電源の入れ直ししか手がありませんでした）。グリスの塗り直し、電力上限（`scripts/gpu-limits.sh`。高温のカードに 55〜65W など）、下記の温度管理で解決しました。ただし、55W の上限でも、長いセッション（128k のコンテキスト、長い生成）で、そのカードが91°C に達しました。そのため、モデルを切り替えるのではなく、上限を動的に下げる方式にしています。
- **Polaris のランタイム PM（BACO）**が原因で、`sensors` が N/A になったり、`power1_cap` が「Device or resource busy」を返すことがあります。`gpu-limits.sh` は、そのため `power/control` に `on` を書き込みます。
- hwmon の番号は再起動で変わるので、温度は PCI アドレスで引いています。

## 温度管理

古い GPU を狭いケースに入れると、過熱します。ウォッチドッグ（15秒間隔）が、各 GPU の edge 温度（`/sys/class/hwmon`。hwmon の番号は再起動で変わるので、PCI アドレスで引きます）を読み、次の3段階で対処します。

| 段階 | 条件 | 動作 |
|---|---|---|
| 1. 電力スロットル | 高温の GPU が `soft_c`（85°C）以上 | その GPU の電力上限を、1周期ごとに `step_w`（5W）ずつ、`min_w` まで下げます。`relax_c`（78°C）未満に戻ったら、`base_w` まで戻します。**同じモデルが動き続け**、速度だけ落ちます |
| 2. 縮退モデル（任意） | それでも `fallback_c`（90°C）以上で、`fallback_model` が設定されている | 高温の GPU を使わない軽いモデルに切り替えます。`fallback_model` を空にすれば、モデルは切り替えません |
| 3. 停止（最後の手段） | どれかの GPU が `stop_c`（92°C）以上 | llama-server を止め、全 GPU が `resume_c`（75°C）未満になるまで、自動復旧を保留します |

### セットアップ

1. `/etc/llm-switcher/gpu-limits.conf` に、GPU と通常の上限を書きます。たとえば `GPU_CAPS="0000:17:00.0=55 0000:65:00.0=85"`（`<PCI アドレス>=<ワット>`。アドレスは `lspci | grep VGA` で調べます）。
2. `./scripts/install.sh --gpu-limits` を実行します。起動時に上限を設定するサービスと、小さな root 用ヘルパー（`/usr/local/sbin/gpu-cap.sh`）、そのヘルパーだけをあなたのユーザーに許可する sudoers の設定が入ります。ヘルパーは、`GPU_CAPS` にある PCI アドレスだけを受け付け、値をドライバの最小・最大に収めます。`power1_cap` の書き込みには root が必要なので、制御サーバーが直接は行えません。
3. `config.toml` に、次のように書きます。

```toml
[thermal]
enabled = true
fallback_model = ""          # モデルは切り替えない

[thermal.gpu_pci]
Vulkan0 = "0000:17:00.0"     # llama.cpp のデバイス名 -> PCI アドレス
Vulkan1 = "0000:65:00.0"

[thermal.power]
enabled = true
[thermal.power.base_w]
"0000:17:00.0" = 55
"0000:65:00.0" = 85
[thermal.power.min_w]        # 記載のない GPU は、制御しません
"0000:17:00.0" = 35
```

4. 動作はログで確認できます。`journalctl -u llm-crush-switcher -f | grep -E 'power|thermal'` で、`[power] 0000:17:00.0 -> 50W OK` のような行が出ます。

### 注意

- **負荷中の上限の変更には、注意してください。** 筆者の高温の GPU は、重い処理の最中に上限を変更していたときにハングしたことがあります。原因は確認できていません（継続した発熱のほうが、可能性は高いと考えています）。そのため、変更は5W と小さな刻みにしてあります。最初は、ヘルパーを手で試してください。`sudo -n /usr/local/sbin/gpu-cap.sh 0000:17:00.0 50`
- 筆者の RX 470 ×2 の環境では、高温のカードを 45〜50W に絞っても、生成の速度に、体感できる差は出ませんでした（デコードは、主にメモリ帯域が律速のため）。何かを調整する前に、`base_w` を下げてみる価値があります。ログを見て、上限が2つの値の間（たとえば 50W ⇄ 55W）を、1〜2分おきに行き来するようなら、`base_w` か `relax_c` を下げて、負荷中に変更し続けない状態に落ち着かせてください。
- スロットルは、速度と引き換えに、動き続けることを優先する仕組みです。上限が長時間 `min_w` に張り付くなら、冷却（ファンの回転数、ホコリ、エアフロー、グリス）を見直してください。負荷中に、`temp1_input`、`fan1_input`、`pwm1`、`power1_cap` を見ます。
- `soft_c`、`relax_c`、`min_w` は、出発点の値です。お使いのカードに合わせて調整してください。
- `amdgpu` の hwmon に出る AMD の GPU だけが対象です。

## HTTPS（リバースプロキシ）

`control_server.py` は、平文の HTTP で動きます。HTTPS とパスワードが必要なら、9000番の前にリバースプロキシを置いてください（9000番が、パネルと API の両方を配信します）。[Caddy](https://caddyserver.com) の例が、[`caddy/Caddyfile.example`](caddy/Caddyfile.example) にあります。

- **LAN 内だけ**: `tls internal` で、Caddy が自前の CA から証明書を発行します。Caddy のルート証明書を信頼するまで、ブラウザは警告を出します。サーバー上では、たいてい `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt` にあります。これを PC にコピーして、信頼してください（macOS: キーチェーンアクセスの「システム」に追加し、「常に信頼」に設定）。
- **インターネットから**: 実際のドメインを使うと、Let's Encrypt の証明書が自動で取得されます。`basic_auth` **と** `server.auth_token` の両方を有効にして、本当に必要か、よく考えてください。このサービスは、プロセスを起動できます。

パネルを HTTPS で開いたときの制限:

- Crush やログの端末（ttyd）と llama-server は、平文の HTTP のままです。HTTPS のページの中に、HTTP のページは埋め込めない（混在コンテンツ）ため、パネルは、それらのタブを**埋め込まず、新しいブラウザタブで開き**ます。また、ロード待ちの表示は、`/health` の確認ではなく、15秒の固定待ちになります。
- ttyd のポートも、HTTPS で中継すれば（`/term/crush` のようなパス方式で）解決しますが、実装していません。認証なしで ttyd のポートを公開しないでください。Crush の端末は、書き込み可能です。

## セキュリティ

このサーバーは、**あなたのマシン上でプロセスを起動します**。ブラウザ端末（ttyd）は、ポートに届く誰にでも、**書き込み可能な Crush セッション**を見せます。

- 既定の bind は `127.0.0.1` です。LAN のアドレスに bind する場合は、`server.auth_token` **と** `crush.ttyd_credential` を設定し、9000番と 7681〜7684番をファイアウォールで絞ってください。
- インターネットへの公開は、できれば避けてください。サーバー自身に TLS はありません。公開するなら、リバースプロキシで TLS を終端し、パスワードを必須にしてください（上記）。
- `config.toml` と `models.toml` は git の管理対象外です。トークンをリポジトリに入れないでください。

## 状態と制限

- 日常的に使っている、筆者の非公開の制御サーバーが元です（Ubuntu 26.04、Dell Precision 5820、Xeon W-2123、RAM 32GB、RX 470 8GB ×2、llama.cpp b13716、Crush v0.99.0。`openai-compat` でのツール呼び出しは、Crush v1.2.1 でも確認）。
- この公開版は、リファクタリングしたものです（設定の TOML 化、機能の任意化。非公開版の SD / VLM / RAG 検索のエンドポイントは除外）。偽の `llama-server` を使って、動作を確認しました（切り替え、認証、ウォッチドッグの復旧、tokens/s の取得）。電力スロットル・縮退・停止のロジックは、模擬の温度でも確認しました（段階的な引き下げ、ヒステリシス、下限、停止）。筆者の非公開版では、長いセッションの実機で動作を確認しました。高温のカードの上限が 55W から 45W まで下がって戻り、モデルの切り替えも停止も起きず、生成が遅くなったとも感じませんでした（ベンチマークは未実施）。ttyd、DuckDuckGo、埋め込みの経路は、元のロジックのまま移しましたが、**サンドボックスのテストでは再実行していません**。問題があれば、報告してください。
- 1ユーザー、同時に1モデル（`--parallel 1`）、1台のマシンが前提です。

## ライセンス

このリポジトリは MIT です（[LICENSE](LICENSE)）。

このリポジトリは Crush を**含まず、再配布もしません**。Crush のライセンスは [FSL-1.1-MIT](https://github.com/charmbracelet/crush/blob/main/LICENSE.md) です（ソース公開型。各リリースは2年後に MIT になる。Crush と競合する商用製品は対象外）。`-hf` でダウンロードするモデルには、それぞれのライセンスがあります。
