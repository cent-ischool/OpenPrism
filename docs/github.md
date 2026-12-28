# Working with GitHub

Link a project to a folder of a GitHub repository. Tables and figures made on your computer come in with **Pull**, and the text you write in OpenPrism goes back with **Push**. OpenPrism never syncs by itself: nothing moves until you press a button.

## 1. Make a token

OpenPrism uses an access token that you create on GitHub and can limit to single repositories.

1. On GitHub, open **Settings → Developer settings → Personal access tokens → Fine-grained tokens** and press **Generate new token**.
2. Under **Resource owner**, choose who owns the repository: you, or your organization. An organization may have to approve the token before it works.
3. Under **Repository access**, choose **Only select repositories** and pick the ones you need.
4. Under **Permissions → Repository permissions**, set **Contents** to **Read and write**. GitHub adds *Metadata: Read-only* by itself. Nothing else is needed.
5. Generate the token and copy it. GitHub shows it only once.

In OpenPrism, open **Account** (menu at the top right), paste the token under **GitHub** and connect. It is stored encrypted and never shown again. When it expires, make a new one and paste that.

Everybody who pulls or pushes in a shared project connects their own account, so commits carry the right name.

## 2. Link a folder

Keep the paper in a folder of its own, for example `paper/`. Your code and data stay out of OpenPrism, and OpenPrism never changes anything outside that folder.

- **A new project:** *Projects → Import project → Choose a repository…*, then choose the repository, branch and folder.
- **A project you already have:** open it, choose **GitHub** in the bar on the right, and press **Link a repository…**. Then press **Pull** once. Files that are the same on both sides are matched, files that differ are shown to you, and nothing is deleted.

Workspace owners and admins, and the person who created the project, can link and unlink. Unlinking changes no files.

## 3. From your analysis to the paper

Let R write into the linked folder:

```r
library(ggplot2)
fit <- lm(mpg ~ wt, data = mtcars)

ggsave("paper/fig1.png", ggplot(mtcars, aes(wt, mpg)) + geom_point(), width = 5, height = 3)
writeLines(sprintf("The estimate is %.2f.", coef(fit)[["wt"]]), "paper/results.tex")
```

```bash
git add paper
git commit -m "New results"
git push
```

In OpenPrism, open **GitHub** on the right (or press **Refresh** if it is open), press **Pull**, and compile. The paper refers to the files as usual, with `\input{results}` and `\includegraphics{fig1.png}`.

## 4. From the paper to your computer

The GitHub panel lists the files that changed here. Say what you changed, press **Push**, and all of it becomes one commit on the linked branch. On your computer:

```bash
git pull
```

If somebody pushed to the branch since your last pull, OpenPrism asks you to pull first, also when their commit was outside your folder. It never overwrites commits on GitHub.

## When both sides changed

- **Different files, or different lines of one text file:** combined for you.
- **The same lines, or the same figure:** you see both and choose **Keep mine** or **Use GitHub's** for each file. Nothing changes until you press **Apply**, and closing the window leaves everything as it was.

Before a pull changes anything, the project is saved in **Versions** ("Saved before a pull from GitHub"), so you can always go back. If you need parts of both sides, keep one, then copy the rest from that version.

People who are typing while you pull keep what they type.

## What is not supported

These files stay on GitHub as they are and are listed in the panel:

- files stored with **Git LFS** (often large figures or data),
- symbolic links and submodules,
- files over 50 MB.

A linked folder can hold up to 4,000 files and 500 MB. Files that `.gitignore` names are not treated specially: a push sends every file of the project, so delete what you do not want in the repository. The PDF that OpenPrism compiles is not a project file and is not pushed.

## If something goes wrong

| Message or problem | What to do |
|---|---|
| The repository is not in the list, or "Not found on GitHub, or the token has no access to it" | The token does not include it. Edit the token on GitHub and add it under *Repository access*. |
| You can pull but not push: "The GitHub token is not allowed to do this" | Set **Contents** to **Read and write** on the token. |
| "GitHub does not let you push to …: the branch is protected" | Link another branch, push there, and open a pull request on GitHub. |
| "GitHub refused the token" | It expired or was deleted. Make a new one and paste it on the Account page. |
| "The folder … does not exist on this branch" | It was renamed or removed on GitHub. Unlink, then link the new folder. No files are lost. |
