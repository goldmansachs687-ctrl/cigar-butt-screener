# 参与贡献 · Contributing

[简体中文](#简体中文) · [English](#english)

## 简体中文

欢迎用中文或英文报告问题、提出改进、修正文档或提交代码。

### 提交 Issue

1. 先在仓库的 Issues 页面搜索关键词。已有相关讨论时，可以在原 Issue 中补充你的发现。 [浏览 Issues](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/issues)
2. 登录 GitHub 后，点击 **New issue**，填写能说明问题的标题和正文。功能建议请描述使用场景和希望解决的问题。 [新建 Issue](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/issues/new)
3. 报告错误时，附上 Python 版本、运行命令、预期结果和实际输出。有财务数据或估值差异时，尽量注明估值日（`--as-of`）、股票代码或 SEC CIK，以及相关申报文件链接。使用最小、可公开分享的输入帮助复现。
4. 检查标题和正文后，点击 **Submit new issue**。

### 本地运行测试

使用 Python 3.9 或更高版本。测试使用 Python 标准库，可在离线环境从仓库根目录运行。

```sh
python3 -B -m unittest discover -s tests -v
```

只跑估值脚本的测试时，可以按测试文件名筛选。

```sh
python3 -B -m unittest discover -s tests -p 'test_screen.py' -v
```

### 提交 Pull Request

1. 在项目首页点击 **Fork**，克隆你自己的 fork，然后创建一个工作分支。将命令中的 `YOUR-USERNAME` 换成你的 GitHub 用户名。 [项目首页](https://github.com/goldmansachs687-ctrl/cigar-butt-screener)

   ```sh
   git clone https://github.com/YOUR-USERNAME/cigar-butt-screener.git
   cd cigar-butt-screener
   git switch -c describe-your-change
   ```

2. 修改相关文件并运行测试。检查 `git status` 和 `git diff`，用 `git add` 暂存本次改动，再提交并推送分支。

   ```sh
   git commit -m "Describe your change"
   git push -u origin describe-your-change
   ```

3. 打开原仓库的 **Pull requests**，点击 **New pull request** 并选择 **compare across forks**。目标分支选原仓库的 `main`，来源分支选你 fork 中的 `describe-your-change`。 [创建 PR](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/compare) · [GitHub 操作说明](https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/creating-a-pull-request-from-a-fork)
4. 填写标题，在描述中说明改了什么、原因是什么、如何验证。可用 `#123` 关联 Issue，或用 `Fixes #123` 标记已解决的问题。确认分支和改动后，点击 **Create pull request**。

## English

Contributions are welcome in English or Chinese. You can report a bug, suggest an improvement, update the documentation, or submit a code change.

### Open an issue

1. Search existing issues for the relevant terms. If there is already a discussion, add your findings there. [Browse issues](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/issues)
2. Sign in to GitHub, select **New issue**, and give it a descriptive title and body. For feature requests, describe the use case and the problem you want to solve. [Open a new issue](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/issues/new)
3. For bugs, include your Python version, the command you ran, and the expected and actual results. For a financial data or valuation discrepancy, include the valuation date (`--as-of`), the ticker or SEC CIK, and links to the relevant filings when available. Use a minimal input you can share publicly.
4. Review the title and body, then select **Submit new issue**.

### Run tests locally

Use Python 3.9 or later. The tests use the Python standard library and run offline from the repository root.

```sh
python3 -B -m unittest discover -s tests -v
```

To run just the valuation script tests, filter by test filename.

```sh
python3 -B -m unittest discover -s tests -p 'test_screen.py' -v
```

### Submit a pull request

1. Select **Fork** on the project page, clone your fork, and create a working branch. Replace `YOUR-USERNAME` with your GitHub username. [Project home](https://github.com/goldmansachs687-ctrl/cigar-butt-screener)

   ```sh
   git clone https://github.com/YOUR-USERNAME/cigar-butt-screener.git
   cd cigar-butt-screener
   git switch -c describe-your-change
   ```

2. Make the change and run the tests. Review `git status` and `git diff`, stage the relevant files with `git add`, then commit and push your branch.

   ```sh
   git commit -m "Describe your change"
   git push -u origin describe-your-change
   ```

3. In the original repository, open **Pull requests**, select **New pull request**, and choose **compare across forks**. Set the base to the original repository's `main` and the compare branch to `describe-your-change` in your fork. [Open a pull request](https://github.com/goldmansachs687-ctrl/cigar-butt-screener/compare) · [GitHub instructions](https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/creating-a-pull-request-from-a-fork)
4. Fill in the title and explain what changed, why, and how you verified it in the description. Reference a related issue with `#123`, or use `Fixes #123` if the PR resolves it. Review the branches and changes, then select **Create pull request**.
