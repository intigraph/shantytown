"""The defer flag's earlier name is a hidden, deprecated alias of --admin-reason.

Briefs and scripts written before the rename pass the old flag; an install that
dropped it would refuse every one of them at parse time.
"""
import pytest

from shantytown import cli

OLD_FLAG = '--sattler-reason'
BASE = ['work', 'defer', 'item-1', 'bead', '--reason', 'resume_when: closed:item-2']


def test_old_flag_sets_the_same_value_as_the_new_one():
    old = cli.build_parser().parse_args(BASE + [OLD_FLAG, 'why'])
    new = cli.build_parser().parse_args(BASE + ['--admin-reason', 'why'])
    assert old.admin_reason == new.admin_reason == 'why'
    assert not hasattr(old, 'sattler_reason')


def test_neither_flag_given_leaves_the_empty_default():
    # The alias must not overwrite the new flag's default with its own sentinel.
    assert cli.build_parser().parse_args(BASE).admin_reason == ''


def test_help_does_not_name_the_old_flag(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(['work', 'defer', '--help'])
    out = capsys.readouterr().out
    assert '--admin-reason' in out
    assert OLD_FLAG not in out
