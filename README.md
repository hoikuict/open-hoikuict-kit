# オープン保育ICT おまかせキット

**v0.1.0-beta.1 · 架空データでの評価専用 · Ubuntu Server 24.04 LTS / x86_64**

[オープン保育ICT](https://github.com/hoikuict/open-hoikuict)をミニPC 2台で動かし、片方が停止しても同じ URL で職員の作業を再開できるか試すためのキットです。世代ごとに SQLite と添付を同期し、停止を検知すると残る側が引き継ぎます。管理者ホームに停止した側と対応手順が出て、再同期すると緑の復旧通知に変わります。

> [!WARNING]
> 実在する園・園児・職員の情報は入れないでください。機器間だけが通信できなくなると両側で更新が発生し得ます。分岐を検出すると両履歴を保全して処理を止めます。最後の書き込みが必ず残る保証はありません。Pillow に未修正の既知の問題があり、該当する画像演算の読み込みを制限しています。[安全上の注意](SECURITY.md)を先にお読みください。

| 試したいこと | 手順 |
| --- | --- |
| 1台で試験用アプリの起動とログインを確認 | [外部に公開せず試す](#offline) |
| 2台で同じ URL を使う | [導入・SSH・公開経路の設定](docs/setup.md) |
| 片側停止・復旧、警告の確認 | [運用と復旧、試作機の測定結果](docs/operations.md) |
| 本体とのバージョン対応 | [アプリの組み立て](docs/app.md) |

## 仕組み

```mermaid
flowchart TB
    U[職員ブラウザー] -->|同じ HTTPS URL| T[専用の Cloudflare Tunnel]
    T --> EA[A の入口]
    T --> EB[B の入口]
    EA --> A[A 稼働中]
    EB --> B[B 待機中]
    A <-->|SSH で履歴を照合・同期し、待機側の要求を転送| B
    A --- DA[(A の保存データ)]
    B --- DB[(B の保存データ)]
```

図は A が稼働中の例です。運転中に Windows や別の監視用 PC は使いません。インターネットから利用する構成では回線・ルーター・DNS・Cloudflare が必要です。初回は両機の照合を待ちます。切替中は一時的に HTTP 503 になることがあります。投稿直後に応答がないときは、再送前に一覧を確認してください。

<a id="offline"></a>
## 外部に公開せず試す

専用の一般ユーザーと新しい作業ディレクトリを使います。Git、Python 3.12、python3-venv が必要です。最初の取得とパッケージの導入にはネット接続が必要です。初期設定後の試験は外部サーバーや実機の SSH に接続しません。

```bash
umask 077
git clone --no-checkout https://github.com/hoikuict/open-hoikuict.git
git clone --branch v0.1.0-beta.1 https://github.com/hoikuict/open-hoikuict-kit.git
cd open-hoikuict-kit
chmod 700 .
python3 prepare_app.py ../open-hoikuict
python3 -m venv venv
venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-linux.lock
venv/bin/python -m pip check
KIT_APP_SOURCE=../open-hoikuict venv/bin/python -B -m unittest discover -s tests
```

次の操作は `pilot.example.invalid` 専用です。新しい架空の管理者を作り、同じ試験用パスワードを2つの処理に渡します。ログイン画面やサーバーは公開されません。既存の初期データは上書きできません。

```bash
(
  set -e
  set +x
  trial_password=$(venv/bin/python -c 'import secrets;print(secrets.token_urlsafe(30)+"Aa8!")')
  printf '%s\n' "$trial_password" | venv/bin/python -B configure.py a pilot.example.invalid
  printf '%s\n' "$trial_password" | venv/bin/python -IB smoke.py
)
```

`PASS: offline ASGI` が出れば、実際のアプリで未認証アクセスの拒否、ログイン、管理者通知、CSRF、架空の投稿、復旧、ログアウトと初期データの不変性を確認できています。試験後も秘密情報を含むデータが作業先に残ります。2台の導入には別の新しいディレクトリを使ってください。

## 対応範囲

- 職員向けの試験構成です。保護者、打刻端末、メール、プッシュ通知の本番運用は対象外です。
- アプリ本体を同梱せず、[対象コミット](https://github.com/hoikuict/open-hoikuict/commit/ca21619e7166da2f7e14ac36f04a1140c8ce17d7)を組み立て時に固定して、管理者通知などの差分を適用します。上流の最新版に自動追従しません。
- 同期対象の展開後の上限は合計64 MiB、2,048ファイル、履歴は最大10万世代です。HTTPの入出力には最大6 MiBの制限があります。保存先の空き容量を監視してください。古い世代の自動削除はありません。
- 既存園からのデータ移行、競合の自動マージ、本番環境の自動更新には対応していません。

[今回の検証範囲と既知の制約](RELEASE.md) · [MIT License](LICENSE)
