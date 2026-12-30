# オープン保育ICT おまかせキット

**作業版（未リリース） · 架空データでの評価専用 · Ubuntu Server 24.04 LTS / x86_64**

[オープン保育ICT](https://github.com/hoikuict/open-hoikuict)をミニPC 2台で動かし、片方が停止しても同じ URL で職員の作業を再開できるか試すためのキットです。世代ごとに SQLite と添付を同期し、停止を検知すると残る側が引き継ぎます。管理者ホームに停止した側と対応手順が出て、再同期すると緑の復旧通知に変わります。

> [!WARNING]
> 実在する園・園児・職員の情報は入れないでください。機器間だけが通信できなくなると両側で更新が発生し得ます。分岐を検出すると両履歴を保全して処理を止めます。最後の書き込みが必ず残る保証はありません。Pillow に未修正の既知の問題があり、該当する画像演算の読み込みを制限しています。[安全上の注意](SECURITY.md)を先にお読みください。

| 試したいこと | 手順 |
| --- | --- |
| 1台で試験用アプリの起動とログインを確認 | [外部に公開せず試す](#offline) |
| 2台で同じ URL を使う | [導入・SSH・公開経路の設定](docs/setup.md) |
| 片側停止・復旧、警告の確認 | [運用と復旧、試作機の測定結果](docs/operations.md) |
| 稼働機での手動・定期バックアップと切替後の確認 | [バックアップの運用と試験](docs/operations.md#backups) |
| 同期できる量、何件残るか、空き容量の警告 | [差分同期・世代管理と旧版からの更新](docs/capacity.md) |
| 本体とのバージョン対応 | [アプリの組み立て](docs/app.md) |

### 作業版で追加した差分同期とバックアップ機能

通常の保存では、相手に不足する DB・添付のブロックを同期します。SSD の空きが少なくなると、管理者ホームに対象機と対応の目安が表示されます。

通常は稼働中の1台だけが管理者の手動依頼と定期実行を処理します。切替後は新しい稼働機が同期済みの依頼と予定を引き継ぎます。検査済みのバックアップは作成した機器に残し、もう1台へ ZIP を非同期で複製します。新方式の成功分は最新30件と少なくとも7日分、各機の比較元を残します。**ZIP は暗号化されません。** 機器外への暗号化保管と隔離環境での復元試験は別途必要です。

以下と導入手順の `git clone --branch v0.1.0-beta.1` は公開済みの版を取得します。このタグには追加機能が含まれていません。追加機能を試す場合は、キットの取得箇所でこの作業版のソースを新しい `open-hoikuict-kit` ディレクトリに用意し、`cd` 以降の手順に進みます。2台で試すときは両機で同じ作業版を使ってください。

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

作業版でバックアップの単体試験だけを再実行する場合は、次のコマンドを使います。役割変更時の中断と引継ぎ、空き容量不足、結果の取り違え、ZIP の双方向コピーと不一致の拒否などを一時ディレクトリと模擬処理で確認します。公開 URL での操作や実機での復元は試験範囲に含みません。

```bash
venv/bin/python -B -m unittest discover -s tests -p 'test_*backup*.py' -v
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
- 差分同期の上限は展開後合計 512 MiB、8,192ファイル、管理情報 16 MiB、履歴は最大10万世代です。初期 ZIP は展開後 64 MiB まで、通常の HTTP 本文は送受信それぞれ最大 6 MiB です。同期履歴と保存ブロックは自動削除されません。[容量と保全の注意点](docs/capacity.md)を確認してください。
- 既存園からのデータ移行、競合の自動マージ、本番環境の自動更新には対応していません。

[v0.1.0-beta.1 の検証範囲と既知の制約](RELEASE.md) · [MIT License](LICENSE)
