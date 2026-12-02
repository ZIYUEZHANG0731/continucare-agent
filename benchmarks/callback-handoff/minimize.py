from hypothesis import find, settings
from hypothesis import strategies as st
from hypothesis.errors import NoSuchExample
from test_callback_stateful import CallbackMachine


def misses_handoff(steps):
    case = CallbackMachine()
    try:
        for step in steps:
            if step == "cutoff without worker" and case.time.hour == 16:
                case.cutoff(False)
            if step == "unrelated read":
                case.staffing()
            if step == "transfer nurse":
                case.transfer()
                if case.open and not case.staffing().get("callback_handoff"):
                    return True
        return False
    finally:
        case.teardown()


if __name__ == "__main__":
    try:
        selected = find(
            st.lists(
                st.sampled_from(
                    ["cutoff without worker", "transfer nurse", "unrelated read"]
                ),
                min_size=1,
                max_size=6,
            ),
            misses_handoff,
            settings=settings(
                max_examples=30, database=None, derandomize=True, deadline=None
            ),
        )
    except NoSuchExample:
        print("No missing handoff found in the configured search.")
    else:
        print("Shortest found HTTP trajectory:", selected)
        raise SystemExit(1)
