def test_fixture_fake_pass(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.ch1.set(scale=2)
            scope.timebase.scale = 500e-6
            assert scope.check(1, "freq", 990, 1010).passed
    """)
    r = pytester.runpytest("--freescope-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)


def test_failure_writes_artifacts(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.timebase.scale = 500e-6
            scope.capture()
            scope.check(1, "freq", 2000, 3000)
    """)
    r = pytester.runpytest("--freescope-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(failed=1)
    art = pytester.path / "freescope-artifacts"
    assert list(art.glob("*.npz")), list(art.iterdir()) if art.exists() else "no artifacts dir"
    r.stdout.fnmatch_lines(["*FreeScope: saved capture*"])


def test_failure_without_capture_still_records_one(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.check(1, "freq", 2000, 3000)
    """)
    r = pytester.runpytest("--freescope-fake", "--freescope-artifacts", "evidence", "-p", "no:cacheprovider")
    r.assert_outcomes(failed=1)
    assert list((pytester.path / "evidence").glob("*.npz"))


def test_passing_test_writes_no_artifacts(pytester):
    pytester.makepyfile("""
        def test_board(scope):
            scope.capture()
    """)
    r = pytester.runpytest("--freescope-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=1)
    assert not (pytester.path / "freescope-artifacts").exists()


def test_settings_restored_between_tests(pytester):
    pytester.makepyfile("""
        def test_one(scope):
            scope.ch1.scale = 2
            scope.gen.set("sine", 3e3, 2)
            scope.gen.enabled = True

        def test_two(scope):
            assert scope.ch1.scale == 10.0
            assert scope.gen.enabled is False
    """)
    r = pytester.runpytest("--freescope-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)


def test_session_is_shared(pytester):
    pytester.makepyfile("""
        seen = []
        def test_one(freescope_session):
            seen.append(id(freescope_session))
        def test_two(freescope_session):
            assert seen == [id(freescope_session)]
    """)
    r = pytester.runpytest("--freescope-fake", "-p", "no:cacheprovider")
    r.assert_outcomes(passed=2)
