# jira-to-github-migration

Jira Cloud(`https://mbk-agile.atlassian.net`)の課題を GitHub Issues と GitHub Projects (v2) へ移行するツールです。

## 移行される内容

| Jira | GitHub |
|---|---|
| 課題キー・要約 | Issue タイトル `[ABC-123] 要約` |
| 説明 (HTML→Markdown) | Issue 本文(先頭に元課題リンク・メタ情報) |
| コメント | Issue コメント(投稿者・日時付き) |
| 課題タイプ / 優先度 / コンポーネント / ラベル | ラベル (`type:*`, `priority:*`, `component:*`, `jira:<KEY>`) |
| 担当者 | Assignee(`config.json` の `user_map` で対応付け) |
| ステータス | Project の Status フィールド |
| ステータスカテゴリ = Done | Issue を Close |
| 親課題 (Epic / 親タスク) | Sub-issue |
| 添付ファイル | 本文に Jira 上のリンクを記載(ファイル自体は移行しない) |

`state/migrated.json` に移行済みの課題を記録するため、途中で止まっても再実行すれば続きから処理します(重複作成されません)。

## セットアップ

### 1. トークン発行
- **Jira API トークン**: https://id.atlassian.com/manage-profile/security/api-tokens
- **GitHub PAT**: Classic なら `repo` + `project`、Fine-grained なら移行先リポジトリの *Issues: Read and write* と *Projects: Read and write*。  
  ※ `GITHUB_TOKEN` は個人アカウントの Projects を操作できないため PAT が必要です。

### 2. このリポジトリの Secrets / Variables
Settings → Secrets and variables → Actions

| 種類 | 名前 | 値 |
|---|---|---|
| Secret | `JIRA_EMAIL` | Atlassian アカウントのメールアドレス |
| Secret | `JIRA_API_TOKEN` | Jira API トークン |
| Secret | `MIGRATION_GH_TOKEN` | GitHub PAT |
| Variable(任意) | `JIRA_BASE_URL` | 既定値 `https://mbk-agile.atlassian.net` |

### 3. 移行先の準備
1. 移行先リポジトリと GitHub Project (v2) を作成します。
2. Project の Status フィールドに、`config.json` の `status_map` / `status_category_map` の値と同じ名前の選択肢を作成します(既定値は `Todo`, `In Progress`, `Done`)。
3. `config.json` を編集します。
   - `status_map`: Jira ステータス名 → Project の Status 選択肢名
   - `status_category_map`: `status_map` にないステータスの代替(`new` / `indeterminate` / `done`)
   - `user_map`: Jira `accountId` → GitHub ログイン名
   - `issue_type_labels`: 課題タイプ → ラベル名
   - `delay_seconds`: Issue 作成ごとの待機秒数(GitHub の二次レート制限対策)

## 実行手順(GitHub Actions)

Actions → **Migrate Jira to GitHub** → *Run workflow*

1. `mode = list-projects` で Jira スペース(プロジェクト)のキー一覧を確認します。
2. `mode = dry-run`、`jira_project_keys`、`target_repo`、`project_number` を指定して内容を確認します(書き込みは行いません)。
3. `mode = migrate`、`max_issues = 5` などでテスト移行して結果を確認します。
4. `max_issues = 0` で全件を移行します。

`mode = migrate` の実行後は `state/migrated.json` が自動でコミットされます。  
別の移行先でやり直す場合は、`state/migrated.json` を `{}` に戻してください。

## ローカル実行

```bash
pip install -r requirements.txt
export JIRA_BASE_URL=https://mbk-agile.atlassian.net JIRA_EMAIL=... JIRA_API_TOKEN=... GH_TOKEN=...
python migrate.py --list-jira-projects
TARGET_REPO=owner/repo JIRA_PROJECT_KEYS=ABC PROJECT_NUMBER=1 DRY_RUN=true python migrate.py
```

## 注意事項
- GitHub の作成系 API には二次レート制限(目安: 80 件/分、500 件/時)があります。件数が多い場合は `max_issues` で分割するか、`delay_seconds` を大きくしてください。レート制限に達した場合は自動で待機して再試行します。
- 1 回のジョブの上限は 6 時間です。途中で終了した場合は同じ入力で再実行してください。
- スプリントは移行対象外です。必要であれば Project の Iteration フィールドを手動で設定してください。
