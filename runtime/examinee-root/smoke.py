from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

import awkward as ak
import numpy as np
import uproot


def main():
    assert version("uproot") == "5.6.8"
    assert version("awkward") == "2.8.9"
    assert version("numpy") == "2.5.4"
    with TemporaryDirectory() as directory:
        path = Path(directory) / "events.root"
        with uproot.recreate(path) as root_file:
            events = root_file.mktree("Events", {"mass": "var * float64", "weight": "float64"})
            events.extend(
                {
                    "mass": ak.Array([[1.0, 2.0], [], [3.0]]),
                    "weight": np.array([1.0, -0.5, 2.0]),
                }
            )
        with uproot.open(path) as root_file:
            arrays = root_file["Events"].arrays(["mass", "weight"], library="ak")
            assert ak.to_list(ak.num(arrays.mass)) == [2, 0, 1]
            assert ak.to_list(ak.flatten(arrays.mass)) == [1.0, 2.0, 3.0]
            assert float(ak.sum(arrays.weight)) == 2.5
    print("ROOT TTree and jagged-array round trip passed")


if __name__ == "__main__":
    main()
