import typer
from icd.commands.create import create
from icd.commands.doctor import doctor
from icd.commands.explain import explain
from icd.commands.update import update

app = typer.Typer(
    name="icd",
    help="[bold blue]ICD-CLI[/bold blue] — Intelligent Companion for Developers",
    rich_markup_mode="rich",
    add_completion=False,
    no_args_is_help=True,
)

app.command("create")(create)
app.command("explain")(explain)
app.command("update")(update)
app.command("doctor")(doctor)


if __name__ == "__main__":
    app()
