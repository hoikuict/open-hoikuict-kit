# Ubuntu 2台での導入手順

**架空データ限定。** 検証専用の2台と未使用の公開名を用意します。運用中の園のサーバーや既存のトンネルに重ねて導入しないでください。最初に[制約と安全上の注意](../SECURITY.md)を読みます。1台で試す場合は[オフライン試験](../README.md#offline)までで止めます。

## 1　両機を準備

Ubuntu Server 24.04 LTS、x86_64、Python 3.12、OpenSSH、Git、systemd のユーザーサービスを使います。専用の一般ユーザーで作業し、ホームに第三者が書き込めないこと、A と B で機器名・SSH ホスト鍵が異なることを確認してください。時刻を同期し、ルーター側で管理用 IP を予約します。管理・同期用 SSH は管理 LAN 内に限定します。公開用のポート転送は不要です。

```sh
sudo apt install git python3-venv openssh-client openssh-server curl
umask 077
cd "$HOME"
git clone --no-checkout https://github.com/hoikuict/open-hoikuict.git
git clone --branch v0.1.0-beta.1 https://github.com/hoikuict/open-hoikuict-kit.git
cd ~/open-hoikuict-kit
chmod 700 .
python3 prepare_app.py "$HOME/open-hoikuict"
python3 -m venv venv
venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-linux.lock
venv/bin/python -m pip check
KIT_APP_SOURCE="$HOME/open-hoikuict" venv/bin/python -B -m unittest discover -s tests
```

[組み立ての対象と固定版](app.md)を確認します。両機で同じタグ・依存一覧を使います。以下で `$HOSTNAME_KIT` は自分が管理する未使用の専用 DNS 名です。両機で同じ小文字の値を入力します。スキーム、末尾の点、パス、ポートは含めません。

```sh
cd ~/open-hoikuict-kit
umask 077
read -r -p 'Kit hostname: ' HOSTNAME_KIT
```

## 2　A だけで初期データを生成

```sh
venv/bin/python -B configure.py a "$HOSTNAME_KIT"
```

`kit-admin` の試験専用パスワードを2回入力します。20〜120文字で、他と共有しないランダムなものを使い、管理担当者が保管します。コマンド引数に書きません。画面に出た SHA-256 を B 側で照合します。

A で生成した `transfer.zip` は DB、パスワードの検証情報、アプリ秘密鍵を含みます。ホスト鍵を端末で照合済みの管理用 SSH などで、B の専用ユーザーのホーム直下に新規ファイル `kit-initial.zip` として移してください。メール、公開リンク、Issue、Git は使いません。次は B で実行します。

```sh
chmod 600 "$HOME/kit-initial.zip"
read -r -p 'SHA-256 displayed on A: ' SEED_SHA
venv/bin/python -B configure.py b "$HOSTNAME_KIT" "$HOME/kit-initial.zip" "$SEED_SHA"
```

両機で表示される SHA-256 が一致することを確認します。B 側で独立して初期化したり、A の `HEAD.json` を移したりしません。失敗した場合は起動せず、生成物を隔離し、原因を確認して空の作業先で準備し直します。初期設定後は `seed/` と受け渡し用 ZIP を公開領域の外で保護し、不要な複製を残さないでください。

## 3　A から B への同期用 SSH

ここでは A と B の予約済み IPv4 を使います。**A で** B のユーザー名と IP を指定し、新しい専用鍵を作ります。既存鍵を上書きしません。

```sh
umask 077
read -r -p 'B username: ' B_USER
read -r -p 'B IPv4: ' B_IP
printf '%s@%s\n' "$B_USER" "$B_IP" > twin/host
ssh-keygen -q -t ed25519 -N '' -C kit-sync-only -f twin/peer
ssh-keyscan -T 5 -t ed25519 "$B_IP" > twin/known_hosts
ssh-keygen -lf twin/known_hosts
ssh-keygen -lf twin/peer.pub
```

**B の本体** で `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` を実行し、A の `known_hosts` に表示された指紋と全文を照合します。取得しただけの鍵は信用せず、一致しなければ中断します。同期用の公開鍵 `twin/peer.pub` だけを管理用 SSH で B の `~/kit-peer.pub` に移し、B 側でも `ssh-keygen -lf ~/kit-peer.pub` の結果が A と一致することを確認します。秘密鍵 `twin/peer` は A から移しません。

B の `~/.ssh/authorized_keys` に、次の形式で**制限した1行だけ**を追加します。`A_IP` は A の予約済み IPv4、`B_USER` は B の専用ユーザー、最後の `ssh-ed25519 ...` は照合済みの公開鍵全文に置き換えます。ホームが `/home/B_USER` の場合の例です。既存の管理用エントリーは維持します。

```text
from="A_IP",restrict,command="cd /home/B_USER/open-hoikuict-kit && exec /home/B_USER/open-hoikuict-kit/venv/bin/python -Bu twin.py bridge" ssh-ed25519 ... kit-sync-only
```

[OpenSSH の鍵制限](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT)を参照してください。所有者を確認し、B の `~/.ssh` は 700、`authorized_keys` は 600、A の `twin/peer` は 600 にします。同期鍵で対話シェル、ポート転送や任意の管理コマンドを許可しません。

## 4　先にローカルで確認

両機でインストール先に同名ユニットがないことを確認し、次を実行します。B を先に、続いて A を起動します。ログインせずに再起動後も動かす場合は管理者がこの専用ユーザーの linger を有効にします。

```sh
cd ~/open-hoikuict-kit
mkdir -p ~/.config/systemd/user
install -m 600 systemd/hoiku-public-{pair,edge}.service ~/.config/systemd/user/
sudo loginctl enable-linger "$(id -un)"
systemctl --user daemon-reload
systemctl --user enable --now hoiku-public-pair.service hoiku-public-edge.service
curl --noproxy '*' -fsS http://127.0.0.1:18181/_g5s
```

起動直後は相手を待ちます。両機の `sample.tip` と `active` が一致し、`sample` 内で `mirrored`、`connected`、`accepting` が両方で真、`blocked` が両方で偽、`serving` が片方だけ真になるまで、トンネルを開きません。`18181`、`18184`、`18185` はすべてループバック専用です。

## 5　専用の公開経路を追加する場合

インターネットに出す前に、管理者がドメインの権限、既存 DNS、試験の公開期間、停止責任者を確認します。初回は Cloudflare Access 等で評価担当者だけに絞ることを推奨します。**GitHubでのコード公開だけではトンネルは作られません。**

1. 管理端末で [Cloudflare の公式手順](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/create-local-tunnel/)に従い、専用のローカル管理トンネルを1件作ります。アカウント管理用 `cert.pem` は管理端末だけに置きます。既存のトンネルと認証情報は流用しません。
2. [公式の配布元](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/)から両機に同じ検証済みの `cloudflared` をキット直下に配置します。実行ファイルのモードは 700。新しいトンネル専用の認証 JSON だけを両機の `connector.json` として安全に配置し、600 にします。
3. 両機で以下を実行します。既存の `tunnel.yml` には上書きしません。生成された経路が専用名の `127.0.0.1:18184` と、それ以外の 404 だけであることを確認します。

```sh
cd ~/open-hoikuict-kit
venv/bin/python -B make_tunnel.py
./cloudflared tunnel --config "$PWD/tunnel.yml" ingress validate
install -m 600 systemd/hoiku-public-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now hoiku-public-tunnel.service
curl --noproxy '*' -fsS http://127.0.0.1:18185/ready
```

4. 管理端末で専用名が空いていることを再確認し、`cloudflared tunnel route dns <UUID> <専用名>` で公開経路を追加します。HTTPS を強制し、動的画面のキャッシュを無効にしてください。公開名の `/staff/login` で職員ログイン、未ログインの `/` でログインへの転送、`/_g5s` で 404 を確認します。その後[運用手順](operations.md)に沿って試験します。
5. 公開を止めるときは **両機で** `systemctl --user disable --now hoiku-public-tunnel.service` を実行します。管理者が対象の専用 DNS とトンネルを照合して廃止し、認証情報を失効させます。
