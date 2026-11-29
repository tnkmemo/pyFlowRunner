# pyFlowRunner

- 版：1.0（仕様確定版）
- 対象：Python 3 製 CLI ワークフロー Runner の PoC
- 位置付け：これまでの対話で確定した仕様を統合した実装・テストの基準。旧 Bash／TSV 版 `SPEC.md` は置き換える。

## 1. 目的とスコープ

pyTaskFlow形式のプロジェクトJSONに Task、Artifact、依存関係、Command、Checkerを定義し、Runnerが **依存関係順に逐次実行・検証・記録** する。Python、Bash、生成AI CLIを含め、任意の非対話型CLIを同じ方式で起動する。

PoCに含む：

- JSONの構造・参照検証、循環依存検出
- 明示的なTask依存とArtifactの入出力に基づく暗黙依存の統合
- source付きArtifactの取り込みと起動時の1回限りの検証
- TaskごとのCommandとArtifactごとの任意Checker
- Task実行順制御、スキップ判定、タイムアウト、ログ・判定結果保存
- ファイルおよびディレクトリ型Artifactの受け渡し

PoCに含まない：並列実行、再試行・AI修正ループ、キャッシュ、入力の書き込み防止、Artifactのスナップショット・履歴、検証後の変更監視、GUI操作、JSON形式のvalidate診断出力、環境構築や追加スクリプトの自動配布。

## 2. CLI

```bash
pyflowrunner validate project.json
pyflowrunner run project.json [--runs-dir DIR] [--timeout N]
```

- `validate` はJSONを解析し、構造・型・参照関係・依存関係を検証する。外部ファイルの存在・可読性、実行可能ファイルの存在・起動可否は確認せず、Command/Checkerを実行しない。
- `run` は最初に `validate` と同じ静的検証を行う。設定エラーがあればrunディレクトリを作成せず終了する。
- `--runs-dir` 既定値：起動時のカレントディレクトリ（以下「起動cwd」）内の `runs/`。
- `--timeout N` はCommandおよびChecker（source付きArtifactのCheckerを含む）共通のタイムアウト秒数。既定600秒。`N` は正の数とする。
- `project.json`、`--runs-dir`、各Artifactの相対 `source` パスは **起動cwd基準** で解決する。JSONファイルの所在ディレクトリ基準にはしない。
- Runnerの正常な `run` 標準出力には、作成したrunディレクトリの絶対パスを表示する。進捗・エラーは標準エラーに表示する。

終了コード：

| コマンド | コード | 意味 |
| --- | ---: | --- |
| `validate` | `0` | 静的検証合格 |
| `validate` | `2` | JSON解析・構造・参照などの設定エラー |
| `run` | `0` | 全Taskと全source付きArtifactが `pass` |
| `run` | `1` | `fail` または `skipped` が1件以上あり、`error` はない |
| `run` | `2` | 設定エラー、Runner内部エラー、Taskまたはsource付きArtifactの `error` が1件以上 |
| `run` | `130` | Ctrl+C（SIGINT）で中断した場合の通常の終了コード |

優先順位は `2 > 1 > 0`。**使用されないsource付きArtifactの不合格／エラーもrun全体の終了コードに反映する。** SIGINTによる即時中断は通常の判定処理とは独立する。

## 3. JSONスキーマ

### 3.1 全体構造

```json
{
  "project_name": "Example Project",
  "tasks": [
    {
      "id": "T001",
      "name": "成果物の生成",
      "inputs": ["A001"],
      "outputs": ["A002"],
      "command": "./run.sh"
    }
  ],
  "artifacts": [
    {
      "id": "A001",
      "link": "data/input.csv",
      "type": "file",
      "source": "./data/input.csv",
      "checker": "./check_input.py"
    },
    {
      "id": "A002",
      "link": "result/output.csv",
      "type": "file",
      "checker": "./check_output.py"
    }
  ],
  "dependencies": []
}
```

| JSONオブジェクト | 必須キー | 任意キーと既定値 |
| --- | --- | --- |
| ルート | `tasks`, `artifacts` | `project_name`（省略可）、`dependencies`（`[]`） |
| Task | `id`, `inputs`, `outputs` | `name`（省略可）、`command`（なし） |
| Artifact | `id`, `link` | `type`（`"file"`）、`source`（なし）、`checker`（なし） |
| Dependency | `from`, `to` | その他は無視 |

- `tasks`, `artifacts`, `dependencies`, `inputs`, `outputs` はJSON配列。`tasks` は少なくとも1件を要求する。`artifacts` はTaskの出力参照要件から、正常な設定では少なくとも1件必要になる。
- `project_name`, `name`, `link`, `source` は文字列。`link` は保存先名を導ける非空文字列。`source` を指定する場合は非空文字列。
- Task/Artifact IDはそれぞれ `^[A-Za-z0-9_-]+$` に合致する非空文字列。大文字小文字を区別し、各種別内で一意。Task IDとArtifact IDが同じ文字列であることは許可する。
- `inputs` は0個以上、**`outputs` はちょうど1個** のArtifact IDを指定する。
- 同一Taskの`inputs`内で同じArtifact IDを重複指定してはならない。また同一Taskの入力IDと出力IDを一致させてはならない。
- 同じArtifactを複数の異なるTaskの`inputs`から参照するのは許可する。
- 一つのArtifactを`outputs`で生成するTaskは高々1つ。複数のTaskが同じArtifactを出力する設定はエラー。
- `type` は `"file"` または `"directory"` のみ。
- `dependencies` の要素は `{ "from": "先行Task ID", "to": "後続Task ID" }`。両IDは存在するTaskを参照する。
- `command` と `checker` は省略可能な非空文字列。 `command` は実行ファイルのパスまたは引数付きコマンドを指定し、`checker` は実行ファイルのパスを指定する。
- Runner未対応の追加属性は **警告なしで無視** する（例：Taskの `status`, `group`, `resources`, `x`, `y`、Artifactの `name`）。既知属性の型不正や必須属性欠落はエラー。
- JSONのTask `status` はRunnerの実行結果 `status` には影響しない。

### 3.2 Artifactのsource条件

| Artifactの生成元Task | Command | `source` | 静的検証 | 動作 |
| --- | --- | --- | --- | --- |
| なし | ― | あり | 有効 | 外部入力。run開始時に取り込み・検証 |
| なし | ― | なし | **エラー** | 出所不明のArtifactは禁止 |
| あり | あり | なし | 有効 | Commandが生成 |
| あり | あり | あり | **エラー** | Command生成物にsource併用は禁止 |
| あり | なし | あり | 有効 | 人手作成の成果物をrun開始時に取り込み・検証 |
| あり | なし | なし | 有効 | 既定のrun出力先の実在確認。新規runでは通常 `fail` |

`source` は生成元Taskの有無にかかわらず、**存在すればすべてrun開始時に取り込み・検証**する。`link` は外部入力の代用にはならない。

### 3.3 既存pyTaskFlow JSONとの互換性

参考サンプル `sample_project(1).json` の `project_name`、`tasks`、`artifacts`、`dependencies` という枠組みを維持する。サンプルの `status/group/resources/x/y` は無視できる。ただしサンプルは `source` と `command` が未定義のため、**入力用Artifact（生成元TaskがないArtifact）にsourceを補完しなければvalidateで不合格になる**。元JSONを無修正で実行可能とは保証しない。

## 4. 依存関係と実行順

1. JSONの各 `dependencies` にある `from -> to` を明示依存として追加する。
2. Artifactの出力元Taskを調べ、別のTaskの `inputs` に含まれていれば、出力元Task -> 入力先Task を暗黙依存として追加する。
3. 同じTask間の依存関係は、明示・暗黙が重なっていても **1本に統合** し、警告しない。JSONで明示依存を重複記述していても同様に統合する。
4. 自己依存と循環依存は `validate` エラー。
5. トポロジカル順を採用し、**その時点で未処理・かつ全先行Taskの処理結果が確定しているTaskのうち、JSONの `tasks` 配列内で最も前にあるもの** を毎回選ぶ。失敗・スキップしたTaskも「処理結果が確定した」と扱い、その後続を選択対象にする。
6. 実行順序は依存グラフとJSON記述順から一意に決まる。失敗によって並べ替えない。1件ずつ逐次処理する。

重要：**実行可能（順番が来た）と、Commandを起動してよいことは別**。選択後に次章の依存状態と入力Artifact状態を調べて実行または `skipped` を確定する。

## 5. Artifactの保存・取り込み

runディレクトリは実行ごとに作成する。Artifactの実体パス：

```text
<absolute-runs-dir>/<run-id>/artifacts/<artifact-id>/<basename(link)>
```

- `basename(link)` は `link` の最後のファイル名／ディレクトリ名。`link` は論理パスであり、その元の親ディレクトリ構造はrun保存先に再現しない。
- `link` にWindowsの `C:\\Project\\docs\\A001.docx` のような区切りが含まれる場合、**`/` と `\\` の両方をパス区切りとして**末尾要素を得る。空のbasenameや `.`／`..` は不可。
- Artifact IDは安全な英数字等に限定済み。basenameによってrun外へ脱出するようなパスは許可しない。
- `source` の相対パスは起動cwdから絶対化する。`file` はファイルを、`directory` はディレクトリ全体を、上記のrun内パスへコピーする。コピー元は変更しない。
- sourceがない生成Artifactについては、Runnerが上記パスをCommandに通知し、Commandがそこへ生成する。Runnerは同パスの成果物を自動作成しない。
- Artifactの種類 `file`／`directory` と、実体の種類が一致することを確認する。空ファイルや空ディレクトリはそれだけでは不合格としない。
- 入力ArtifactはTaskディレクトリへコピーしない。Taskはrun内にある実体の**絶対パス**を受け取る。
- Artifactへのアクセスを読み取り専用に変更したり、ファイル変更をロックしたりしない。変更後の再検証・履歴保存も行わない。**検証済みの入力Artifactが後続CLIにより変更されても、PoCでは以前の検証結果を再利用する**。

### 5.1 source付きArtifactの事前処理

静的検証合格後、**Task実行前に、未使用分も含むすべてのsource付きArtifactを1回ずつ**取り込み・検証する。

1. `source` からrun内Artifactの保存先へコピーする。
2. 実体が存在し、宣言した `type` と一致することを確認する。
3. `checker` があれば、`checks/<artifact-id>/` で1回だけ実行する。
4. 判定を `checks/<artifact-id>/result.json` に保存し、Taskの後続判定に再利用する。**Task評価時に再実行しない。**

sourceが見つからない場合はArtifact `fail`、アクセス権・読み込み・コピーのI/O失敗は `error`。Checkerの終了コードは第7章に従う。source取り込み失敗後はCheckerを起動しない。型不一致は `error` とする。

source付きArtifactのCheckerは、そのArtifactを出力として持つCommand未設定Taskがある場合でも、前処理でのみ実行する。後続のTaskがArtifactを参照する場合は、この検証結果と（必要に応じて）生成元Taskの最終状態の双方を確認する。

## 6. Task判定と実行フロー

### 6.1 Taskの開始条件

選択したTaskについて、次の条件を**両方**満たす場合のみ評価を進める。

- 直接依存するすべてのTaskが `pass`。
- `inputs` のすべてのArtifactが `pass`（source付きArtifactは事前検証結果、sourceなしArtifactは出力元Taskの処理結果および出力確認結果）。

条件不成立なら **`skipped`**。Command/Checkerは実行しない。入力Artifactが0個なら入力側の条件は真。独立Taskは失敗の有無によらず処理を続ける。

### 6.2 CommandありTask

1. Task専用ディレクトリと `context.json` を作成する。
2. `command` を起動する。終了コードが0以外なら **`error`** とし、Checkerを起動しない。
3. 出力Artifactが存在しなければ、または宣言した `type` と一致しなければ **`error`**。Checkerは起動しない。
4. Artifactに `checker` があれば実行し、0は `pass`、1は `fail`、2以上は `error`。Checkerがなければ `pass`。
5. `fail`、`error` で生成された途中成果物も削除せず、runディレクトリに残す。

### 6.3 CommandなしTask

- 出力Artifactに `source` があれば、**起動時に保存したArtifact検証結果**を再利用し、依存条件が通っている場合、その結果（`pass` / `fail` / `error`）をTask結果とする。Checker再実行なし。
- 出力Artifactに `source` がなければ、Taskの出力実体パスの存在と宣言 `type` をチェックし、なければ `fail`、型不一致は `error` とする。実体が適切で `checker` があれば実行し、判定をTask結果に反映する。Checkerがなければ `pass`。
- 新規runではsourceなし・Commandなしの成果物は通常存在しない。これは構造上は許可するが、実行時 `fail` となる。

### 6.4 スキップ理由

結果には、下記を必ず持たせる（スキップ以外は空配列）。

```json
{
  "status": "skipped",
  "reason": "dependency_not_passed",
  "blocked_by_tasks": ["T001", "T002"],
  "blocked_by_artifacts": ["A003"]
}
```

- `blocked_by_tasks` は **直接**依存Taskのうち `pass` 以外のID一覧。
- `blocked_by_artifacts` は **直接**入力Artifactのうち `pass` 以外のID一覧。
- 両方該当する場合も両配列に全件格納。原因IDは重複なし、JSONのTask／inputs記述順に並べる。間接的な原因は個々のresult.jsonをたどる。
- `reason` は **依存Taskを優先**する。`blocked_by_tasks` が非空なら `dependency_not_passed`、それ以外で `blocked_by_artifacts` が非空なら `input_artifact_not_passed`。

## 7. Command・Checker起動規約

### 7.1 JSONとプロセス

- Commandは `"command": "./run.sh"` または `"command": "bash run.sh --label 'two words'"` のように指定できる。文字列全体が既存のファイルを指す場合はそのパスを使い、それ以外は引用符を扱う `shlex.split` で実行ファイルと引数に分ける。区切り記号や変数展開はシェルで評価されない。
- Commandの実行ファイルとCheckerの相対パスはプロジェクトJSONのあるディレクトリを基準とする。Commandの実行ファイル名に `/` がなくプロジェクト内に同名ファイルがない場合は `PATH` から探す。`bash run.sh ...` 形式では `run.sh` もプロジェクトJSONのあるディレクトリを基準に解決する。他の引数は解析した値のまま渡す。直接起動するスクリプトには実行権限とshebangを設定する。
- RunnerはCommandの引数列の末尾に `context.json` の絶対パスを追加する。Checkerには同じパスを唯一の位置引数として渡す。どちらもPython `subprocess` に引数配列を渡し、`shell=False` を指定する。
- 起動元の環境変数を継承し、`RUNNER_CONTEXT` のみRunnerから絶対パスで設定／上書きする。
- `stdin` は `DEVNULL`。プロセスに対話入力を要求しない。
- stdoutとstderrは、プロセス実行中に**直接ファイルへ書き込む**。Runnerがメモリに蓄積したり、ターミナルへリアルタイム転送したりしない。
- stdout／stderrのログは該当処理ごとに `wb` で開く。PoCではTaskの再試行を行わないため、試行別ログは持たない。
- 追加のスクリプト、設定ファイル、入力ArtifactはTaskディレクトリへ自動コピーしない。外部CLIが必要とするものは実行可能なPATHや絶対パス等で明示する。

### 7.2 子プロセスのcwd

| プロセス | cwd |
| --- | --- |
| Task Command | `<run-dir>/tasks/<task-id>/` |
| Task出力ArtifactのChecker | `<run-dir>/tasks/<task-id>/` |
| source付きArtifactの事前Checker | `<run-dir>/checks/<artifact-id>/` |

### 7.3 context.json

**Task用** `tasks/<task-id>/context.json` の最小構造：

```json
{
  "task_id": "T001",
  "inputs": {
    "A001": "/absolute/runs/RUN/artifacts/A001/input.csv"
  },
  "outputs": {
    "A002": "/absolute/runs/RUN/artifacts/A002/output.csv"
  }
}
```

**source付きArtifactの事前Checker用** `checks/<artifact-id>/context.json`：

```json
{
  "task_id": null,
  "inputs": {},
  "outputs": {
    "A001": "/absolute/runs/RUN/artifacts/A001/input.csv"
  }
}
```

`inputs` と `outputs` はArtifact IDをキー、実体の絶対パスを値とするJSONオブジェクト。Task用の `outputs` は単一要素のオブジェクトとする。Commandと同じTaskに属するCheckerは同じTask用context.jsonを使う。CommandなしTaskでもCheckerを実行する場合はTask用context.jsonを作る。外部Checkerは専用のchecks用context.jsonを使う。

### 7.4 Checkerの契約

| Checker終了コード | 判定 | 意味 |
| ---: | --- | --- |
| `0` | `pass` | 検証合格 |
| `1` | `fail` | 成果物の品質・内容が不合格 |
| `2` 以上 | `error` | Checkerの実行・内部エラー |

- Checkerのstdoutは**`checker.report.txt`** にそのまま保存。構造化レポートの出力は要求しない。
- Checkerのstderrは `checker.stderr.log` に保存。
- 起動失敗、シグナルによる異常終了、タイムアウトは `error`。Checkerがない場合は成果物の存在・型確認のみで `pass`。
- Commandのstdout／stderrは `command.stdout.log` / `command.stderr.log` に保存。
- Commandが非0終了した場合、結果は `error`。Checkerは実行しない。

### 7.5 タイムアウト

- CommandおよびCheckerをそれぞれ独立して同じ上限秒数で監視する（既定600秒）。
- タイムアウト時は子プロセス**グループ**にSIGTERMを送信し、短い猶予の後、残存する場合はSIGKILLを送る。PoCの実装既定の猶予は5秒とする。
- タイムアウトは `error` として理由コード `command_timeout` / `checker_timeout` を記録する。途中までのログ・Artifactは残す。再試行なし。
- Ctrl+Cでは**即時中断**を優先し、後処理・最終summary更新を保証しない。子孫プロセスの完全な終了も保証しない。残っているログ・summaryは保持する。

## 8. 結果保存形式・更新規則

### 8.1 ディレクトリ構造

```text
runs/
  20261124_103015_a1b2c3d4/            # 実際のrun-idは実行時に決定
    summary.json
    artifacts/
      A001/
        input.csv
      A002/
        output.csv
    checks/
      A001/
        context.json
        checker.report.txt
        checker.stderr.log
        result.json
    tasks/
      T001/
        context.json
        command.stdout.log
        command.stderr.log
        checker.report.txt
        checker.stderr.log
        result.json
```

- `run-id` はローカル時刻 `YYYYMMDD_HHMMSS` と8桁のランダム16進文字列を `_` で連結したもの。ディレクトリは排他的に新規作成し、衝突時は別IDで再試行する。過去のrunは上書きしない。
- 各ログファイルは、その処理が実際に起動された場合に存在する。Checkerなし、起動前にskipなどでは対応するログは存在しない。
- `checks/<artifact-id>/result.json` は**source付きArtifactのみ**の事前検証結果。sourceなしの生成Artifactにはchecksディレクトリのresult.jsonを別途作らない。
- Task resultは `tasks/<task-id>/result.json`。スキップしたTaskについても結果を保存する。

### 8.2 Task result.json

最低限、以下を記録する。追加の実装上の診断キーは許可する。

```json
{
  "task_id": "T001",
  "status": "pass",
  "reason": "checker_passed",
  "blocked_by_tasks": [],
  "blocked_by_artifacts": [],
  "command_exit_code": 0,
  "checker_exit_code": 0,
  "artifact_id": "A002",
  "artifact_path": "/absolute/runs/RUN/artifacts/A002/output.csv",
  "started_at": "2026-11-24T10:30:15+09:00",
  "ended_at": "2026-11-24T10:30:16+09:00",
  "elapsed_seconds": 1.2,
  "logs": {
    "command_stdout": "tasks/T001/command.stdout.log",
    "command_stderr": "tasks/T001/command.stderr.log",
    "checker_report": "tasks/T001/checker.report.txt",
    "checker_stderr": "tasks/T001/checker.stderr.log"
  }
}
```

- `command_exit_code`、`checker_exit_code` は実行しない／起動できなかった場合は `null`。シグナル終了の場合はPythonで得られる負のreturncodeを保持してよい。
- `logs` の各値はrunディレクトリからの相対パス、該当ログ未生成なら `null`。
- `started_at`、`ended_at` はISO 8601のタイムゾーン付き日時（処理なしのskippedは判定処理時刻）。`elapsed_seconds` は秒数。
- `reason` は**固定コード**とし、文章ではない。診断詳細はログ・追加診断情報で確認する。

### 8.3 source付きArtifact result.json

`checks/<artifact-id>/result.json` は同様に `artifact_id`、`artifact_path`、`status`、`reason`、`checker_exit_code`、開始／終了時刻、経過秒数、ログパスを保存する。Checkerなし時は `checker_exit_code: null` とする。

### 8.4 summary.json

```json
{
  "run_id": "20261124_103015_a1b2c3d4",
  "status": "running",
  "exit_code": null,
  "started_at": "2026-11-24T10:30:15+09:00",
  "ended_at": null,
  "elapsed_seconds": null,
  "external_artifacts": [],
  "tasks": []
}
```

- 静的検証合格後にrunディレクトリを作成し、最初に `status: "running"` のsummary.jsonを保存する。
- source付きArtifactの検証結果を1件確定するごと、Taskの判定を1件確定するごとにsummary.jsonを更新する。`external_artifacts` は**すべてのsource付きArtifact**を含む（生成元TaskがあるCommandなしTaskの出力も含む）。
- `tasks` は完了・スキップ確定済みTaskの結果要約を順次追加する。項目には少なくともID、status、reason、result.jsonへの相対パスを含める。`external_artifacts` も同様。
- 全処理終了後、全Task・全source付きArtifactの結果を集計し `status` を `pass` / `fail` / `error` のいずれか、`exit_code` と終了時刻を設定する。`skipped` がある場合でerrorがなければsummaryは `fail` とする。
- Ctrl+C等の即時中断後は直近まで記録した `status: "running"` が残り得る。中断後のsummary書き直しは行わない。

### 8.5 JSONの安全な保存

- すべてUTF-8、`ensure_ascii=False`、`indent=2` を使う。
- `summary.json`、各 `result.json` は **同じディレクトリに一時ファイルを書き、`os.replace()` でアトミックに置換**する。置換中に不完全なJSONを見せないことが目的で、OS障害時の永続化は保証しない。
- ログは直接ファイルへ書き、ログへの原子的な書き込みや途中経過のロールバックはしない。
- 環境変数の全内容や秘密情報を自動的にログ出力しない（子プロセス自身の出力内容はそのまま保存する）。

## 9. reasonコードと判定一覧

以下をPoCで使用する固定 `reason` コードとする。コードの新設は仕様変更として扱う。

| status | reason | 条件 |
| --- | --- | --- |
| `pass` | `completed` | Commandなし、またはCommandありでCheckerなしの検証合格（source付きArtifactのCheckerなしを含む） |
| `pass` | `checker_passed` | Checkerが0を返した、またはsource付き出力のChecker合格結果を再利用した |
| `fail` | `source_missing` | sourceの参照先が存在しない |
| `fail` | `artifact_missing` | CommandなしTaskの出力Artifactがない |
| `fail` | `checker_failed` | Checkerが1を返した／source付き出力のその結果を再利用した |
| `error` | `copy_failed` | sourceのアクセス・読み込み・コピーでI/Oエラー |
| `error` | `artifact_type_mismatch` | Artifactの実体型が宣言 `type` と一致しない |
| `error` | `artifact_missing` | Command成功後に出力Artifactがない |
| `error` | `command_failed` | Commandの起動失敗・非0終了（timeoutを除く） |
| `error` | `command_timeout` | Commandタイムアウト |
| `error` | `checker_error` | Checkerの起動失敗・終了コード2以上・シグナル等（timeoutを除く） |
| `error` | `checker_timeout` | Checkerタイムアウト |
| `skipped` | `dependency_not_passed` | 直接依存Taskにpass以外が1件以上（入力側の問題にも優先） |
| `skipped` | `input_artifact_not_passed` | 依存Taskは全passだが入力Artifactにpass以外が1件以上 |

- sourceなし生成Artifactの品質結果はその生成元Taskの結果により判定する。生成Taskが `skipped` なら、これを参照する別Taskの入力Artifactも `pass` ではない。
- CommandなしTaskがsource付き出力Artifactの `fail` / `error` を引き継ぐ場合、Artifactの固定 `reason` も引き継ぐ。
- source付きArtifactの `source_missing` はファイル／ディレクトリいずれにも適用する。
- Runner内部エラーで判定・記録を継続できない場合は終了コード2で終了する。記録可能なら問題箇所の `error` として残し、そうでなければ既存ログを残して終了する。

## 10. validateの詳細

`validate` は検出できる設定エラーを**可能な限り一括列挙**し、**stderrへ人が読めるテキストのみ**出力する。JSON診断モードはPoC非対応。

検証対象：

1. JSON構文、ルート型、配列／オブジェクト／文字列の型。
2. 必須フィールド、`command` と `checker` の非空文字列、`type` の許容値、`link` のbasenameの安全性。
3. Task/Artifact IDの形式と種別内の重複。
4. `inputs`／`outputs` の数と参照先の存在、同一Task内での重複入力、入力／出力の同一ID。
5. Artifactに対する複数の生成元Taskの有無と `source` 条件。
6. `dependencies` のTask ID参照、自己依存、明示・暗黙依存統合後の循環。
7. 既知属性の型不正。ただし未知属性は無視。

構文解析自体が失敗した場合は構文エラーのみ表示。構造不正により後続の検証ができない部分は無理に推測しない。各診断に `tasks[2].inputs[0]` のようなJSON位置と原因を付け、可能な範囲で複数表示する。

例：

```text
Validation failed: 2 errors

[ERROR] tasks[2].inputs[0]
  Artifact 'A999' is not defined.

[ERROR] tasks[5].id
  Duplicate Task ID 'T003'.
```

成功時は `Validation passed.` とTask数・Artifact数を表示してよい。静的検証ではファイルの実在やCommand/Checkerの実行可能性を判定しない。

## 11. 進捗表示と中断

- `run` の進捗はstderr。Taskについて `[i/N] T001 <name> RUN`、Checker中は `CHECK`、確定時は `pass` / `fail` / `error` / `skipped` とreasonを表示する。
- `name` は省略可能。存在するときだけ表示する。
- stderrがTTYなら同じTaskの表示行をRUN→CHECK→確定状態に更新できる。非TTYなら **各Taskの確定結果1行だけ** を出力する。source付きArtifactの診断は必要に応じて別の説明行に出せるが、Taskの進捗計数には含めない。
- 完了前のCtrl+Cでは即時終了を優先。実行中の子プロセスの完全清掃や全result/summaryの最終書き込みを保証しない。終了コードは通常130。

## 12. 受け入れテスト

最低限、以下を自動テストで確認する。

1. `validate` 正常系、複数構造エラーの同時表示、未知属性の無視、無効な型、無効なID、入力重複、入出力同一ID、出力0件／2件、複数producer、source違反、未定義参照、自己依存・循環依存。
2. 明示依存と暗黙依存の重複除去、JSON順を優先する決定的なトポロジカル順、失敗時にも同じ順序で判定。
3. 0入力・1出力のCommand、複数入力・1出力のCommand、同一Artifactを複数Taskが利用できること。
4. source付きファイルとディレクトリのコピー／型確認、sourceなしの設定エラー、source欠損によるfail、コピーI/O失敗によるerror、未使用source不合格がrun終了コードに反映されること。
5. source付きArtifactのCheckerがrun開始時に**1度だけ**実行され、CommandなしTaskと複数参照Taskが結果を再利用すること。
6. Command成功とCheckerなしpass、Checker 0/1/2以上、Command非0、Command成功後の成果物欠損、Task出力の型不一致、Checker起動失敗。
7. CommandなしTask：source付き出力の検証結果再利用、sourceなし出力欠損によるfail。
8. 依存Task／入力Artifactの不合格によるskipped、両方問題がある場合のreason優先順位、blocked_by配列の全原因記録、独立Taskの継続。
9. Task用・外部Checker用のcontext.json内容、絶対Artifactパス、CommandとCheckerに渡すcontext.jsonの位置引数、`RUNNER_CONTEXT`、子プロセスcwd、stdin空、親環境継承。
10. Command・Checkerのタイムアウト、実行途中のログ保存、終了コード優先順位0/1/2、Ctrl+C後の途中状態の許容。
11. run-id衝突回避、各runの分離、summary更新、result.json生成、JSONのアトミック置換、TTYと非TTYの進捗出力。

## 13. PoC上の注意点と将来拡張

- **既存のpyTaskFlow JSONそのままでは実行できない場合がある**。特にsourceのない入力専用Artifactは静的検証エラーとなる。
- sourceなし・CommandなしTaskは設定上許可されるが、新規runの空の保存先では通常 `artifact_missing` でfailする。人手で事前に作成した成果物を検証する用途には `source` を設定する。
- `link` は論理的な名称・末尾要素取得にのみ用い、そこへCommandの出力を直接作るわけではない。実際の保存先は位置引数で指定されたJSONの `outputs` から取得する。
- `source` の相対パスは起動cwd基準とし、`command` と `checker` の相対パスはプロジェクトJSONのあるディレクトリ基準とする。
- Checkerの合格はその検証時点の状態に対するもの。入力の変更防止や再検証は行わない。
- 将来の生成AI修正ループ（Command → Artifact → Checker → feedback → 再実行）は別フェーズ。PoCでは各TaskのCommandおよびCheckerの実行は1回だけ。
- 将来の候補：複数出力、出力0個Task、構造化Checker結果、入力スナップショット／不変性、再試行、GUI連携、並列処理。
