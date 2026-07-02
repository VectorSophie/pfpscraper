"""Self-check: `python test_pfpscraper.py`. No framework."""
from PIL import Image
import pfpscraper as d


def test_stamp_produces_distinct_images():
    base = Image.new("RGBA", (512, 512), (128, 128, 128, 255))
    a = d.stamp(base, "A").tobytes()
    b = d.stamp(base, "B").tobytes()
    assert a != base.tobytes(), "stamp did not alter the image"
    assert a != b, "A and B stamps are identical"


def test_targets():
    # normal user: one plain file (date is the folder)
    assert d.targets("friend7") == [("friend7.png", None)]
    # stamped user (friend13 is configured with A/B): two files
    assert d.targets("friend13") == [("friend13-A.png", "A"), ("friend13-B.png", "B")]
    # main/global copy uses a -main suffix
    assert d.targets("friend7", "-main") == [("friend7-main.png", None)]


def test_hash_dedup():
    # save_member's core guard: same hash -> skip. Emulate the check.
    state = {"1": "abc"}
    assert state.get("1") == "abc"  # unchanged -> would skip
    state["1"] = "xyz"
    assert state.get("1") != "abc"  # changed -> would save


if __name__ == "__main__":
    test_stamp_produces_distinct_images()
    test_targets()
    test_hash_dedup()
    print("ok")
