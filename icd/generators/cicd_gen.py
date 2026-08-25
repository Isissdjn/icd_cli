from .engine import render


def gen_github_actions(project_name: str, database: str = "sqlite") -> str:
    return render(
        "cicd/github-actions.yml.j2",
        project_name=project_name,
        database=database,
    )


def gen_gitlab_ci(project_name: str, database: str = "sqlite") -> str:
    return render(
        "cicd/gitlab-ci.yml.j2",
        project_name=project_name,
        database=database,
    )
