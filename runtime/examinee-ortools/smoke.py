"""Check the pinned solver can solve and prove optimality offline."""

from importlib.metadata import version

from ortools.sat.python import cp_model


def main():
    assert version("ortools") == "9.15.6755"

    model = cp_model.CpModel()
    first = model.new_bool_var("first")
    second = model.new_bool_var("second")
    model.add(first + second <= 1)
    model.maximize(first + 2 * second)

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    if solver.solve(model) != cp_model.OPTIMAL or (solver.value(first), solver.value(second)) != (0, 1):
        raise SystemExit("OR-Tools CP-SAT failed its offline smoke test")
    print("OR-Tools CP-SAT smoke test passed")


if __name__ == "__main__":
    main()
