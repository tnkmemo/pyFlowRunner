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

## テスト

インストールに使った仮想環境を有効にした状態で、リポジトリのルートから実行します。

```sh
python -m unittest
```
