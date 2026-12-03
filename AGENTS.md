# RISA repository instructions

- Keep README.md and important project information in English, Japanese, and Simplified Chinese. Update all three versions together when changing the project's purpose, entry points, evidence, roadmap, or license.
- After a regular push to the upstream `matsushibadenki/RISA` repository, run `./scripts/sync-github-metadata.sh` to sync the GitHub About description and add the project topics. This script targets upstream. For a fork, manage its metadata separately. Report a metadata sync failure separately from the push result.
- README.md と重要なプロジェクト情報は英語・日本語・簡体字中国語で維持する。目的・利用方法・評価結果・ロードマップ・ライセンスを変更する際は3言語を同時に更新する。
- 上流の `matsushibadenki/RISA` への定期プッシュ後に `./scripts/sync-github-metadata.sh` を実行し、GitHubのAbout説明文とトピックを同期する。フォークの情報は別に管理する。同期に失敗した場合はプッシュ結果と分けて報告する。
- README.md 和重要项目信息应保留英语、日语和简体中文。更新项目目标、使用方法、评估结果、路线图或许可证时，同步更新三种语言。
- 定期推送至上游 `matsushibadenki/RISA` 后，运行 `./scripts/sync-github-metadata.sh` 同步 GitHub About 描述并添加主题。派生仓库的元数据单独管理。同步失败时与推送结果分开报告。
