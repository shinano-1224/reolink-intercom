# Reolink Intercom 設計

## 目的と範囲

Home Assistant のサイドバーから Reolink Video Doorbell WiFi のライブ映像を見て、来訪者と話す。複数台を登録し、画面では一度に一台を選ぶ。通話を開始・終了し、マイクとスピーカーを個別に消音できる。既存の通知設定と通知経路は維持する。本文は実装仕様で、公開資料で確認した挙動はリンク先に示す。

## 前提と制約

- Home Assistant OS で動く GitHub 配布用アプリ（アドオン）とする。標準のアプリリポジトリ形式で配布し、管理者はアプリ設定を保存して「サイドバーに表示」を有効にする。[Home Assistant のリポジトリ形式](https://developers.home-assistant.io/docs/apps/repository/)
- 利用者は LAN または VPN 経由で、端末が信頼する証明書を使った Home Assistant の HTTPS URL を開く。Ingress の iframe でマイク権限が必要になる。カメラでは RTSP と ONVIF を有効にし、標準の RTSP ポート 554 と H.264 サブストリームを使う。[Home Assistant アプリパネル](https://github.com/home-assistant/frontend/blob/dev/src/panels/app/ha-panel-app.ts) · [ブラウザのマイク要件](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia) · [Home Assistant の Reolink 統合](https://www.home-assistant.io/integrations/reolink/)
- go2rtc は v1.11.0 に固定され、アプリに同梱される。ビルド時に Alpine のアーキテクチャに対応する配布バイナリが取得され、固定された SHA-256 チェックサムと照合される。不一致の場合はビルドが中止される。同梱版はアプリの起動と停止に連動する。Home Assistant 内蔵 go2rtc は通常、HTTP API が無効で認証付き Unix ソケットが使われる。[Home Assistant の内蔵設定](https://github.com/home-assistant/core/blob/dev/homeassistant/components/go2rtc/server.py) · [go2rtc v1.11.0](https://github.com/AlexxIT/go2rtc/releases/tag/v1.11.0)
- FFmpeg は Alpine Linux 3.23 の `ffmpeg` パッケージから同梱され、音声変換が必要なときに起動される。バージョンは配布パッケージに従う。NUT 入力、AAC デコード、libopus エンコードが必須。[Alpine Linux 3.23 の FFmpeg](https://pkgs.alpinelinux.org/package/v3.23/community/x86_64/ffmpeg)

## 要件と画面

モバイルは一列で、カメラ選択、映像、状態、操作の順に並べる。映像は `playsinline`、16:9 の枠に全体を収める。トークンは余白 8 / 16 px、文字 16 px、操作領域は縦横 44 px 以上。背景・文字・フォーカスは明暗テーマで区別し、終了の強調色には必ず「通話終了」の文字を添える。切替ボタンの状態は文字と `aria-pressed`、進行状態は `aria-live="polite"` で伝える。

| 状態 | 表示と操作 |
| --- | --- |
| 未設定・待機 | 未設定時はアプリ設定への案内が表示される。設定済みなら、利用者はカメラを選び「ライブ表示」を押す。 |
| 接続中・視聴中 | 接続中は進行状態が表示される。視聴中は映像と「通話開始」「スピーカー」が表示される。スピーカーは初回ミュート。 |
| 権限確認・通話接続中 | 利用者は「通話終了」で取り消す。権限取得と接続の間は「通話開始」が無効にされる。 |
| 通話中 | 「通話終了」「マイク」「スピーカー」が表示される。利用者は「マイク」「スピーカー」で個別に消音する。マイクは送信トラックの `enabled`、スピーカーは動画要素の `muted` で切り替えられる。 |
| 中断・失敗 | 権限、接続、再生の失敗は固定文言で表示される。通話の失敗後は視聴が続き、利用者は「通話開始」で再試行できる。再生がブラウザに制限されたら、利用者は「スピーカー」を押して音声を再生する。 |

利用者が「ライブ表示」を押してから、視聴 answer が検証・適用され、視聴用 PeerConnection が `connected` になるまでの上限は 10 秒。期限までに成立しなければ視聴用接続が閉じられ、接続エラーが表示される。利用者は「ライブ表示」で再試行できる。

アプリの通話画面で利用者が「通話開始」を押したときだけ `getUserMedia({audio: true, video: false})` が呼ばれる。許可後、視聴用 PeerConnection と WebSocket が維持されたまま、マイク専用の PeerConnection と WebSocket が追加で開かれる。送信トラックは初め無効にされる。現在の通話試行で、通話 answer が検証・適用され、通話用 PeerConnection が `connected` になり、マイクトラックの `readyState` が `live` の場合にだけ、送信が有効にされて「通話中」が表示される。マイク取得から 10 秒以内にこの条件がそろわなければ、通話接続の失敗として扱われる。権限ダイアログでの待ち時間は計測の対象外とする。視聴と通話のタイマーは、それぞれの接続が成立するか試行が終了した時点で解除される。

利用者が「通話終了」を押すか、通話の権限取得・シグナリング・接続が失敗または切断されると、通話試行が無効化される。全マイクトラックが停止され、通話用 PeerConnection と WebSocket が閉じられる。OS による停止などでマイクトラックの `ended` が検知された場合も、接続中と通話中のどちらでも同じ終了処理が行われる。映像、受信音声、スピーカー設定は維持される。[マイクトラックの終了イベント](https://developer.mozilla.org/en-US/docs/Web/API/MediaStreamTrack/ended_event)

利用者がカメラを変更するか、`visibilitychange` の hidden、`pagehide`、パネル非表示、視聴用 PeerConnection または WebSocket の切断・失敗が検知されると、視聴と通話の両方が無効化され、全マイクトラック、両方の PeerConnection と WebSocket、映像の割り当てが解放される。パネルの CSS 非表示は `IntersectionObserver` で検知される。利用者は再表示後に「ライブ表示」から再開する。[Page Visibility API](https://developer.mozilla.org/en-US/docs/Web/API/Page_Visibility_API)

視聴と通話にはそれぞれ試行ごとの識別子が割り当てられ、通話試行は開始元の視聴試行にひも付けられる。権限取得、SDP の設定、WebSocket のメッセージと終了、PeerConnection の状態変化、タイムアウトなどの非同期処理では、結果を反映する前に対応する試行が現在も有効か確認される。終了処理では、接続を閉じる前に試行が無効化される。無効化された試行に遅れてマイクが許可された場合、取得されたトラックだけが直ちに停止される。

## 構成と仕様

**Ingress とネットワーク。** ブラウザの HTTPS と WSS は Home Assistant で受け付けられ、Supervisor から Go の HTTP ポート 8099 に転送される。ハンドラに入る前に TCP ピアの IP が `RemoteAddr` で検証され、`172.30.32.2` 以外は 403 で拒否される。サイドバーは管理者に公開され、画面と API には Ingress の相対 URL が使われる。ピアの検証後、WebSocket では一つの HTTPS `Origin` が要求される。許可するオリジンは、保持された `Host` から得られる `https://` のオリジン、または `ha_origin` で固定されたオリジン一つとする。`ha_origin` が設定されていればその値だけが使われる。`Origin` の欠落、不正、複数指定、不一致は 403 で拒否される。`Forwarded` と `X-Forwarded-*` はピアとオリジンの判定に使われない。[Supervisor Ingress](https://contributors.home-assistant.io/apps/guides/ingress/) · [Core の Ingress ヘッダー処理](https://github.com/home-assistant/core/blob/dev/homeassistant/components/hassio/ingress.py)

**メディア。** ブラウザと同梱 go2rtc の ICE / DTLS-SRTP は直接接続される。アプリはブリッジネットワークで動く。Frigate や Home Assistant が使うポートとの競合を避けるため、WebRTC メディア用のポートは TCP / UDP ともに `28555` に固定される。Supervisor の `ports` では、コンテナの `28555/tcp` と `28555/udp` がそれぞれ HA ホストの同じポート番号に割り当てられる。管理者は起動前に HA ホストで両方のポートが空いていることを確認し、アクセス元を LAN / VPN に制限し、ルーターの公開ポート転送を無効にする。コンテナ内の go2rtc の待ち受けには `webrtc.listen: ":28555"` が使われる。両端の ICE サーバーは空配列に設定され、go2rtc の自動収集候補の通知は抑止される。両モードでブラウザに通知される go2rtc 側の ICE 候補は、設定された HA ホストの `ice_ip:28555` の TCP / UDP 候補に限られる。シグナリング用の 8099 と go2rtc API の 1984 はホストに割り当てられない。[go2rtc の ICE 設定](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/webrtc/README.md) · [HA アプリ設定](https://contributors.home-assistant.io/apps/reference/configuration/)

**アプリ設定。** 管理者は `/data/options.json` の `cameras` に対応する HA アプリ設定で、各カメラの `id`、`label`、`host`、`username`、`password` を指定する。`id` は英小文字と数字のグループをハイフンで区切った一意な識別子、`host` は LAN のホスト名または IPv4 とする。管理者はトップレベルに ICE 用の `ice_ip`（LAN / VPN から届くホスト IPv4）を設定する。Ingress までに `Host` が書き換えられる構成では、管理者はトップレベルの `ha_origin` にブラウザから開く HA の HTTPS オリジンを一つ設定する。`ha_origin` にはスキーム、ホスト、必要なポートのみが受理される（例 `https://ha.example.test:8123`）。カメラ一覧 API には `id` と `label` だけが返る。RTSP URL は固定の `/Preview_01_sub` とエンコード済みの認証情報から生成され、go2rtc の設定はアプリ専用の一時ファイル（0600）に保存される。入力項目は固定され、任意の RTSP ソース URL やコマンドは受理されない。Go のログは固定の状態・エラーコードだけを記録し、子プロセスの出力、RTSP URL、SDP、Ingress URL、リクエストヘッダーは記録されない。HA の管理者はアプリ設定とバックアップを保護する。

**ストリーム。** カメラ ID に `-view` または `-talk` を付けた二つの内部名が割り当てられる。視聴用 RTSP には `#backchannel=0` が付けられる。映像は H.264 のまま、受信音声は PCMU または Opus で配信される。AAC の場合は視聴用の候補に `ffmpeg:front-door-view#audio=opus` のように名前付き視聴ストリームを入力とする FFmpeg ソースが追加される。go2rtc v1.11.0 ではこの名前付き入力は NUT パイプで FFmpeg に渡される。通話名には ONVIF バックチャンネルを有効にした RTSP ソース一つが割り当てられ、FFmpeg は使われない。マイク音声は go2rtc とカメラが受け付ける PCMU または Opus でバックチャンネルに送られる。go2rtc の HTTP は `127.0.0.1:1984` で待ち受け、Go からは通話と視聴の接続に `/api/ws`、静止画の取得に `/api/frame.jpeg`、終話の確認に `/api/streams` が使われる。go2rtc の RTSP サーバーは `rtsp.listen: ""` で無効にされる。[go2rtc RTSP](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/rtsp/README.md) · [go2rtc FFmpeg](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/ffmpeg/README.md) · [go2rtc のメディア照合](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/streams/add_consumer.go)

**シグナリング。** HTTP と WebSocket の契約は [OpenAPI](openapi.yaml) に示す。Go 標準ライブラリとフレームを扱う小さな WebSocket ライブラリで実装する。接続先は登録済みのカメラ ID とモードから決まり、例えば `front-door` の場合は `ws://127.0.0.1:1984/api/ws?src=front-door-view` と `ws://127.0.0.1:1984/api/ws?src=front-door-talk` が使われる。許可されたテキストメッセージだけが検証・転送され、片側の切断でその中継の両側が閉じられる。ブラウザの Cookie、ヘッダーと上流の生エラーは中継されない。

- go2rtc の WS v1 では `{type,value}` が使われる。各ソケットで SDP 文字列の `webrtc/offer` が一回送られ、`webrtc/answer` が返される。続いて `webrtc/candidate` の候補文字列が双方向に交換される。視聴と通話の両方で、ブラウザの ICE 収集終了マーカー（候補オブジェクトが `null`、または候補文字列が空）はキューへの追加や送信の前に無視される。実候補は answer の適用まで保持される。両モードで BUNDLE が使われ、リモート候補は answer の適用後に交渉された BUNDLE グループの先頭 MID に適用される。[上流 WS ハンドラー](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/webrtc/webrtc.go) · [候補処理](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/webrtc/candidates.go) · [ブラウザの ICE 候補イベント](https://developer.mozilla.org/en-US/docs/Web/API/RTCPeerConnection/icecandidate_event)
- SDP の m-line の種類・本数・実効方向・有効性が、次のモード別契約に照らして Go で検証される。契約外の offer は上流に転送されず、1008 で閉じられる。契約外の answer はブラウザに転送されず、固定の `signaling_failed` が返され、1011 で閉じられる。`inactive` またはポート 0 の通話 answer では接続失敗として扱われる。視聴とマイクを同じ offer に含めると、視聴側だけが成立してバックチャンネルの欠如が隠れるため、通話の成否はマイク専用の answer で判定される。[上流の SDP 処理](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/pkg/webrtc/server.go)
- 通話終了時はブラウザ側で送信が停止され、通話用 PeerConnection が閉じられる。go2rtc のリソースは PeerConnection の切断検知で解放される。[上流の切断処理](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/pkg/webrtc/conn.go)

| モード | offer の m-line | answer の m-line |
| --- | --- | --- |
| `view` | 有効な映像 `recvonly` 一本と音声 `recvonly` 一本 | offer の順序に対応する有効な映像 `sendonly` 一本と音声 `sendonly` 一本 |
| `talk` | 有効なマイク音声 `sendonly` 一本 | 対応する有効な音声 `recvonly` 一本 |

## 統合と内部制御

アプリ 1.1.3 と統合 2.1.1 を組み合わせる。統合はアプリ 1.1.2 も受け付ける。自動設定では Reolink デバイスごとに映像と来訪センサーが対応付けられる。管理者の承認後にだけ、選択したカメラの設定がアプリに渡される。既存の単独登録と複数台をまとめた登録の両方を扱う。各カメラに通話状態、接続状態、終話ボタンが追加される。

連携先は Supervisor で確認できるローカルアプリか、`https://github.com/shinano-1224/reolink-intercom` から導入したアプリに限る。手動設定でも配布元、スラッグ、内部ホストの対応を確認する。リポジトリ自身が申告した URL だけでは信頼しない。ローカル版のソース確認は管理者が行う。

内部 HTTP ポート 8100 には Bearer トークンが必要で、ホストには公開しない。`GET /v1/cameras` は通話状態を返す。`POST /v1/cameras/{id}/hangup` は対象の送話を終了し、視聴を維持する。ブラウザはこの API を直接使用しない。カメラごとの静止画は Ingress の `GET /api/cameras/{cameraId}/snapshot.jpg` で取得する。カードのセットアップ画面では、利用者の操作で最大5秒間だけマイク入力を端末内で測定する。測定音は送信しない。

## ファイル構成

- `intercom/` は Go サーバー、アプリ定義、Dockerfile、`web/` の画面、第三者表示を含む。
- `custom_components/reolink_intercom/` は設定フロー、配布元の照合、エンティティ、カード、任意で導入する通知ブループリントを含む。
- `repository.yaml` はアプリストア向け、`hacs.json` は統合向けの定義ファイルである。
- `blueprints/` は個別に取り込める通知設定、`tests/` は統合とカードの試験を含む。Go とアプリ画面の試験は `intercom/` にある。

## 運用と受け入れ検証

1. カメラを二台登録し、一覧表示と切替を確認する。LAN と VPN の HTTPS サイドバーで HTML、JavaScript、CSS が読み込まれ、映像と受信音声が再生されることを確認する。AAC のカメラでは RTSP サーバーを無効にした状態で Opus が再生されることを確認する。`28555/TCP` と `28555/UDP` への経路を遮断する場合と視聴 answer が届かない場合の両方で、10 秒以内に接続エラーが表示され、再試行できることを確認する。
2. iOS Safari と Android Chrome の実機で、視聴時に権限要求とマイク使用表示が出ないことを確認する。「通話開始」を押し、同じ視聴用 PeerConnection と WebSocket で映像・受信音声が続く間に、カメラ側で端末の発話、端末側でカメラの音声をそれぞれ確認する。マイクとスピーカーの消音を個別に操作し、通話終了後に同じカメラで再通話する。権限拒否・再生制限時の復帰操作も確認する。
3. バックチャンネルを無効にした RTSP ソースを通話名に割り当て、視聴と受信音声が続く状態で通話を開始する。通話中に遷移せず、エラーまたはマイク取得から 10 秒のタイムアウトでマイクと通話用接続だけが解放されることを確認する。answer が届かない場合も再現し、10 秒で同じ終了処理が行われることを確認する。
4. 権限ダイアログ中と通話接続中に「通話終了」を押す。遅れて返る権限許可や旧接続のイベントで通話が始まらず、取得されたマイクが停止されることを確認する。同じカメラで再試行し、旧試行のイベントが新しい通話に影響しないことを確認する。OS 側でマイクの取得を止め、接続中なら「通話中」に遷移せず、通話中なら終了することを確認する。通話用 PeerConnection と WebSocket もそれぞれ切断する。いずれもマイクと通話用接続だけが解放されることを確認する。
5. 通話中にカメラ変更、タブ非表示、HA の別画面への移動、端末ロックを個別に試す。視聴用 PeerConnection と WebSocket の切断も個別に試し、いずれも両方の接続とマイクが解放されることを確認する。再表示後に「ライブ表示」を押して再開する。
6. Supervisor 外の TCP ピアが転送ヘッダー付きでも拒否されることを確認する。保持された `Host` と、書き換え時に `ha_origin` で固定したオリジンを個別に検証する。欠落、HTTP、複数、不一致の `Origin` と、転送ヘッダーだけで一致する要求が拒否されることを確認する。未登録 ID、追加クエリ、許可外 WS メッセージ、モード違いの offer（視聴への送信、通話への映像・受信用音声・複合 offer）が上流に届かず、契約外の answer（`inactive` やポート 0 を含む）が転送されないことを確認する。MID が `0` 以外の BUNDLE answer で候補が交渉済みの MID に適用されることも確認する。成功時と失敗時の画面・レスポンス・ログにカメラの認証情報と接続 URL が出ないことを確認する。
7. 両モードで、answer の適用前後に ICE 収集終了マーカーを発生させ、候補として送信されないことを確認する。go2rtc 側からは設定された `ice_ip:28555` の TCP / UDP 候補だけが通知されることを確認する。

## 実機で未確認の事項

前版では2台で無音送話と終話を確認した。対象実機のファームウェアごとのバックチャンネル形式、双方向の実音声、終了から再通話可能になるまでの時間、モバイルのバックグラウンド動作は未確認。受け入れ時に対象実機で確認する。
