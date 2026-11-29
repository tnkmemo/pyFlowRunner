# pyFlowRunner

pyTaskFlow 形式のプロジェクトを実行し、タスクや成果物の結果を記録する CLI です。

## インストール

Python 3.10 以上で、このリポジトリのルートから実行します。

```sh
python -m pip install .
```

## 使い方

```sh
pyflowrunner validate project.json
pyflowrunner run project.json
```

`project.json` の `RUN_BASH_SCRIPT` は、`"command": "./scripts/run.sh"` で実行ファイルを指定するサンプルです。サンプルは `artifacts/SCRIPT_OUTPUT/script-output.txt` に `OK` を書き込みます。

引数を取るスクリプトには `"command": "bash run.sh --label 'two words'"` のように指定できます。この例の `run.sh` はプロジェクトJSONのあるディレクトリを基準に解決します。Runner はタスク専用ディレクトリでコマンドを起動し、設定した引数の末尾に `context.json` の絶対パスを追加します。checker には同じパスを位置引数で1つ渡します。

## テスト

インストールに使った仮想環境を有効にした状態で、リポジトリのルートから実行します。

```sh
python -m unittest
```
