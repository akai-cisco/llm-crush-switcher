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
- **熱保護**（AMD GPU）: モデルが使っている GPU が高温になったら軽いモデルへ縮退し、カードが落ちる前に生成を止めます。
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
| config `[thermal]` | `gpu_pci`, `fallback_model` | `Vulkan0` → PCI アドレス（`lspci`）の対応と、縮退先の軽いモデル |
| models | `args`, `device_args`, `embed_device` | モデルごとの llama-server のフラグ |

実際に実行されるコマンドは、`llama-server` + `common_args` + `--host/--port` + `device_args` + モデルの `args` です。同じフラグが複数あると llama-server は**最後のものを採用**するので、モデル側で `--ubatch-size` などを上書きできます。

## 8GB GPU 2枚で運用して分かったこと（llama.cpp、Vulkan/RADV）

筆者のマシンでの実測値です。出発点として参考にしてください。

- **`-ngl` / `--n-gpu-layers` は、必要な場合を除いて指定しない**でください。指定すると llama.cpp の自動フィットが無効になり、収まらないモデルは、空き VRAM に合わせて調整されず、abort します（マシンがハングすることもあります）。MoE モデルでは、どのエキスパートを CPU に置くかを、自動フィットが決めます。
- 最後の数層が GPU から溢れる場合は、`--fit-target 256`（空けておく MiB。既定は 1024）で全層が GPU に戻ることが多いです（28B Dense で 49/53 → 53/53 層、5.8 → 9.3 tok/s）。
- **MoE モデルは、全パラメータが GPU + RAM に収まる必要があります。** 31B-A3B の Q4_0（17.8GB）は、約3.8GB のエキスパートを CPU に置いて、約33 tok/s でした。28B Dense の3bit 版は、約10 tok/s でした。
- ハイブリッド（Mamba）や、スライディングウィンドウのモデルは、KV キャッシュが小さいので、**128k のコンテキストでも、増えるのは数百MB 程度**です。長くする前に、`curl localhost:8080/v1/models` で `n_ctx_train` を確認してください。古い GPU は、入力処理が遅い（約50 tok/s）ので、キャッシュのない10万トークンのプロンプトは、かなり待たされます。
- **発熱**: CPU / 電源の近くにある GPU が94°C に達してハングしました（センサーが511°C を示し、`amdgpu` のエラーが出て、電源の入れ直ししか手がありませんでした）。グリスの塗り直し、電力上限（`scripts/gpu-limits.sh`。高温のカードに 55〜65W など）、熱保護で解決しました。
- **Polaris のランタイム PM（BACO）**が原因で、`sensors` が N/A になったり、`power1_cap` が「Device or resource busy」を返すことがあります。`gpu-limits.sh` は、そのため `power/control` に `on` を書き込みます。
- hwmon の番号は再起動で変わるので、温度は PCI アドレスで引いています。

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

- 日常的に使っている、筆者の非公開の制御サーバーが元です（Ubuntu 26.04、Dell Precision 5820、Xeon W-2123、RAM 32GB、RX 470 8GB ×2、llama.cpp b13716、Crush v0.99.0）。
- この公開版は、リファクタリングしたものです（設定の TOML 化、機能の任意化。非公開版の SD / VLM / RAG 検索のエンドポイントは除外）。偽の `llama-server` を使って、動作を確認しました（切り替え、認証、ウォッチドッグの復旧、tokens/s の取得）。AMD の熱保護、ttyd、DuckDuckGo、埋め込みの経路は、元のロジックのまま移しましたが、**このテストでは再実行していません**。問題があれば、報告してください。
- 1ユーザー、同時に1モデル（`--parallel 1`）、1台のマシンが前提です。

## ライセンス

このリポジトリは MIT です（[LICENSE](LICENSE)）。

このリポジトリは Crush を**含まず、再配布もしません**。Crush のライセンスは [FSL-1.1-MIT](https://github.com/charmbracelet/crush/blob/main/LICENSE.md) です（ソース公開型。各リリースは2年後に MIT になる。Crush と競合する商用製品は対象外）。`-hf` でダウンロードするモデルには、それぞれのライセンスがあります。
