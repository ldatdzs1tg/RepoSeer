import numpy as np
import pytest
from scripts import analyze_release_inactivity_features as analysis
from sklearn.metrics import log_loss

from reposeer.modeling.release_inactivity import sigmoid


def test_case_losses_match_the_training_metric():
    y = np.array([0, 1, 1, 0])
    p = np.array([0.0, 1.0, 0.7, 0.2])
    assert np.isclose(analysis.losses(y, p).mean(), log_loss(y, p))


def test_removing_a_base_input_removes_its_derived_ratios():
    removed = analysis.removal_closure({"release_count_12m"})
    assert removed == {"release_count_12m", "release_growth_log_ratio", "recent_release_share_3m"}
    assert analysis.removal_closure({"release_growth_log_ratio"}) == {"release_growth_log_ratio"}
    assert analysis.removal_closure({"median_release_gap_days_24m"}) == {"median_release_gap_days_24m", "recency_to_median_gap_ratio"}


def test_removing_a_column_also_removes_its_missing_indicator():
    p = {"missing_indicator_columns": [0, 1, 6]}
    assert analysis.design_columns(p, {"releases_total"}) == [0, *range(2, 14), 14, 16]
    assert analysis.design_columns(p, set(), remove_all_indicators=True) == list(range(14))
    with pytest.raises(ValueError, match="every model input"):
        analysis.design_columns(p, set(analysis.FEATURE_NAMES))


def test_permutation_detects_used_input_and_not_an_unused_input():
    class FrozenModel:
        def predict_matrix(self, x):
            return sigmoid(x[:, 0])

    x = np.array([[-2.0, 5.0], [-1.0, 8.0], [1.0, 7.0], [2.0, 6.0]])
    y = np.array([0, 0, 1, 1])
    permutations = [np.array([3, 2, 1, 0]), np.array([2, 3, 0, 1])]
    bootstrap = np.tile(np.arange(len(x)), (5, 1))
    used = analysis.permutation_effect(FrozenModel(), x, y, [0], permutations, bootstrap)
    unused = analysis.permutation_effect(FrozenModel(), x, y, [1], permutations, bootstrap)
    assert used["mean_log_loss_increase"] > 0
    assert unused["mean_log_loss_increase"] == 0
    assert unused["conditional_bootstrap_95_interval"] == [0.0, 0.0]
