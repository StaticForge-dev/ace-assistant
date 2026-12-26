def test_a_remote_release_lifts_only_the_local_stops_it_knew_of() -> None:
    from ace_kernel.killswitch import KillSwitch

    kill = KillSwitch()
    kill.trigger("Telegram /stop", relayed=True)  # relayed stops never count as local
    assert kill.clear_if_known("noah", "") and not kill.is_set()
    kill.trigger("Hotkey")
    known = kill.last_local_stop
    kill.trigger("Stimme")  # newer than what the release names
    assert not kill.clear_if_known("noah", known) and kill.is_set()
    assert kill.clear_if_known("noah", kill.last_local_stop) and not kill.is_set()
    other_run = "000000000000:" + known.split(":")[1]
    kill.trigger("Hotkey")
    assert not kill.clear_if_known("noah", other_run)  # a count from another run proves nothing


def test_a_stop_restored_after_a_restart_is_never_lifted_by_an_older_release(tmp_path) -> None:  # noqa: ANN001
    from ace_kernel.killswitch import KillSwitch

    before = KillSwitch(tmp_path / "STOP")
    before.trigger("Stimme")
    old_known = before.last_local_stop
    after = KillSwitch(tmp_path / "STOP")  # Ace restarted, the stop holds
    assert after.is_set()
    assert not after.clear_if_known("noah", old_known)
    assert not after.clear_if_known("noah", "")
    assert after.clear_if_known("noah", after.last_local_stop)  # a /weiter that knew the restored stop
