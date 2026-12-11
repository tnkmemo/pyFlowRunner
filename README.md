# pyFlowRunner

YAML で定義したステップを、ローカルまたは SSH 接続先で実行するツールです。各ステップは `run` で処理を実行し、成功したら `check` で結果を判定します。実行結果、エラー数、警告数、所要時間を最後に表示します。

## セットアップ

Python 3.8 以上が必要です。ローカル実行には Bash を使います。リポジトリ直下で以下を実行すると、依存ライブラリの PyYAML と `pyflowrunner` コマンドをインストールできます。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## サンプル YAML を生成する

```sh
pyflowrunner init
```

カレントディレクトリに `steps.yaml` を生成します。同名のファイルがある場合は上書きせず、エラーを表示します。生成した設定は同梱の `examples/compile/` を参照します。別のディレクトリで使う場合は、`run` と `check` を手元のスクリプトのパスに変更してください。

生成される YAML は「ステップ設定」の例と同じです。`cfg` で `design` を、`path` で `sdc` を定義します。

## ローカルで実行する

リポジトリに同梱の [steps.yaml](steps.yaml) で、`compile` ステップを実行できます。

```sh
pyflowrunner steps.yaml --step compile
```

- `--step` には `compile,lint` のようにステップ名をカンマ区切りで指定できます。省略時は YAML の定義順で選択します。
- `-N 2` または `--jobs 2` で、ローカルと SSH を合わせて最大 2 ステップを並列実行します。既定値は 1 です。同じ名前のステップを複数回選択した場合、そのステップは直列に実行します。
- ステップの失敗を検知すると、実行中のステップは完了まで処理し、未着手のステップは `SKIP` にします。同梱の `lint` は失敗時の出力を確認するためのサンプルです。

### ステップ設定

```yaml
output: output
cfg:
  design: sample
# Relative paths are resolved from the directory where pyflowrunner is launched.
path:
  sdc: sample.sdc
command:
  compile:
    run: examples/compile/run.sh $design $sdc
    check: examples/compile/check.sh
```

| 項目 | 内容 |
| --- | --- |
| `output` | ローカルの出力先を指定します。実行開始時のローカル日付で `<output>/MMDD` を作成します（12月9日なら `1209`）。相対パスは `pyflowrunner` の起動ディレクトリが基準です。絶対パスも指定できます。 |
| `cfg` | 任意の変数定義。文字列、数値、真偽値を指定できます。 |
| `path` | 任意のパス変数定義。相対パスは `pyflowrunner` の起動ディレクトリを基準に絶対パスに変換します。絶対パスはそのまま渡します。 |
| `command` | ステップ名と設定の対応表。各ステップに `run` と `check` が必要です。 |
| `run` / `check` | Bash で実行するスクリプトのパスと引数。空白を含む引数は引用符で囲めます。引数内の `$name` や `${name}` は `cfg` または `path` の値に展開されます。両方に同じ名前は指定できません。 |

ローカルでは、スクリプトの相対パスは YAML ファイルのあるディレクトリを基準に解決します。スクリプトの作業ディレクトリは `<output>/MMDD/<step>/` です。`run` の標準出力と標準エラーは `<output>/MMDD/<step>/runner.<step>.log` に保存します。

ランナーはステップの結果、再実行の通知、最終サマリーを `<output>/MMDD/runner.log` に追記します。各実行の先頭に開始日時と設定ファイルのパスを記録します。

たとえば `/home/user/project` で `pyflowrunner config/steps.yaml` を実行すると、上の設定の `$sdc` は `/home/user/project/sample.sdc` に展開されます。

### 失敗時にログを渡して前のステップから再実行する

```yaml
output: output
command:
  coding:
    run: scripts/coding.sh "${simulate.log}"
    check: scripts/check_coding.sh
  compile:
    run: scripts/compile.sh
    check: scripts/check_compile.sh
  simulate:
    run: scripts/simulate.sh
    check: scripts/check_simulate.sh
    on_failure:
      restart_from: coding
      max_restarts: 2
```

`simulate` の `check` が有効な結果 JSON を出して非ゼロ終了した場合、`coding` から同じ順序で実行し直します。`max_restarts` は最初の実行を除いた戻り回数で、上の例では最大 2 回です。戻り先は選択した実行順で失敗したステップより前に指定します。ログ参照と `on_failure` は直列実行（`--jobs 1`）で使います。

`${simulate.log}` はローカルステップの引数で使えます。このフローで `simulate` が完了するまでは空文字、完了後は最新の `runner.simulate.log` の絶対パスに展開されます。参照されるログには `check` の終了コード、標準出力、標準エラーも記録します。ログは各試行で上書きされるため、`coding.sh` は起動時に読み取ります。`simulate` は SSH ステップでも構いません。

`coding.sh` は空引数なら初回の処理を行い、ログパスが渡されたら診断を読んで入力を修正できます。Codex を使う場合は、このスクリプトから呼び出します。

## SSH で実行する

ローカルには OpenSSH の `ssh` と `scp` が必要です。ファイル転送には `scp -s` を使うため、接続先で SFTP が利用できる必要があります。接続先には Bash、`mktemp`、`mkdir` が必要です。

下の内容をリポジトリ直下の `steps-ssh.yaml` に保存すると、同梱のスクリプトを接続先へ転送して実行できます。

```yaml
output: output
cfg:
  design: sample
  sdc: sample.sdc
command:
  compile:
    ssh:
      host: build
      workdir: /srv/build/my-project
    inputs:
      - examples/compile/
    run: examples/compile/run.sh $design $sdc
    check: examples/compile/check.sh
    artifacts:
      - compile.log
```

```sh
pyflowrunner steps-ssh.yaml --step compile
```

- `ssh.host` と `ssh.workdir` は必須です。`host` にはホスト名や `~/.ssh/config` の接続先エイリアスを指定します。`workdir` には、接続ユーザーが書き込める既存ディレクトリの絶対パスを指定します。
- 接続ユーザー、ポート、使用する鍵は OpenSSH の設定に従います。実行前に `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes build true` が成功するように、公開鍵認証とホスト鍵の登録を済ませてください。接続タイムアウトは 10 秒です。
- 旧形式の `ssh: build` を使っている場合は、接続先と作業ディレクトリを上の例のようにステップ内へ移してください。

### 入力と成果物

各ステップの実行時に、接続先の `workdir` 配下へ `pyflowrunner.XXXXXXXXXX` 形式の作業ディレクトリを作ります。`run` と `check` はこのディレクトリを共有します。実際のパスはローカルの実行ログに記録され、リモート作業ディレクトリは実行後も残ります。

| 項目 | 内容 |
| --- | --- |
| `inputs` | 実行前に送るファイルやディレクトリ。YAML ファイルのあるディレクトリを基準とし、相対パスを保ってリモート作業ディレクトリに配置します。 |
| `run` / `check` | 相対パスはリモート作業ディレクトリを基準とします。絶対パスを指定すると、サーバー上に事前配置したスクリプトを実行できます。 |
| `artifacts` | 実行後に回収するファイルやディレクトリ。リモート作業ディレクトリを基準とし、相対パスを保ってローカルの `<output>/MMDD/<step>/artifacts/` に保存します。 |

`inputs` と `artifacts` は SSH ステップでのみ使える任意のリストです。ファイル名やディレクトリ名を個別に指定します。絶対パスと `..` を含むパスは設定エラーになります。

SSH ステップでも `path` の相対パスはローカルの起動ディレクトリを基準に展開されます。接続先の作業ディレクトリからの相対パスを引数に渡す場合は、上の `sdc` の例のように `cfg` で定義します。ファイルの転送は `inputs` で指定します。

`run` や `check` が失敗した場合も成果物の回収を試みます。回収処理が完了すると、保存先の成果物ディレクトリを今回回収できた内容で置き換えます。上の例を12月9日に実行すると、実行ログが `output/1209/compile/runner.compile.log` に、成果物が `output/1209/compile/artifacts/compile.log` に保存されます。

## 結果の判定

`check` は標準出力に JSON オブジェクトを1つ出力します。`errors` と `warnings` は必須の整数で、合否は `check` の終了コードで決まります。

```json
{"errors": 0, "warnings": 3}
```

PPA などの測定値を返す場合は、指標名をキーとする任意の `metrics` オブジェクトを追加できます。各指標の `value` は有限の数値で、`unit` は省略可能な文字列です。取得できなかった指標は省略してください。

```json
{
  "errors": 0,
  "warnings": 0,
  "metrics": {
    "worst_slack": {"value": -0.08, "unit": "ns"},
    "total_power": {"value": 12.4, "unit": "mW"},
    "cell_area": {"value": 0.36, "unit": "mm²"}
  }
}
```

測定値は最終サマリーの各ステップの下に表示されます。有効な結果を出力した `check` が非ゼロ終了した場合も測定値は表示されます。閾値を使う場合は `check` 側で判定してください。`metrics` の形式が不正な場合は `FAIL` になります。`TOTAL` はエラー数・警告数・所要時間を表示します。

| 結果 | 意味 |
| --- | --- |
| `PASS` | `run` と `check` が終了コード 0 で完了し、結果の JSON を読み取れました。成果物を指定した場合は回収も成功しています。 |
| `FAIL-RUN` | `run` の実行、または SSH 作業ディレクトリの準備に失敗しました。`check` は省略されます。 |
| `FAIL-STAGE` | 入力の確認またはアップロードに失敗しました。`run` と `check` は開始されません。 |
| `FAIL` | `check` が失敗したか、標準出力から結果の JSON を読み取れませんでした。 |
| `FAIL-FETCH` | 実行とチェックは成功しましたが、成果物の回収に失敗しました。実行やチェックも失敗していた場合は、その結果を維持して回収エラーを表示します。 |
| `SKIP` | 別のステップの失敗により、開始されませんでした。 |

runner の終了コードは、全ステップ成功で `0`、ステップ失敗で `1`、引数や設定のエラーで `2` です。
