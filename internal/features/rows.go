package features

import (
	"strings"
	"time"

	"github.com/ethereum/go-ethereum/common"

	"github.com/amirradjou/exitcheck/internal/check"
)

// What follows is not read by the model. The evaluation uses it to choose and group a dataset's rows.

// CheckLag is how long after its funding the state a check read was: the checked block's time minus fundedAt, in
// seconds. A live check reads the latest block, so this is near zero unless the analyzers fell behind; a backfilled
// one reads a fork of the funding block. A check made hours late sees a pool that may already be pulled, which says
// nothing about what a check at launch would have seen. ok is false when the report has no block time.
func CheckLag(r *check.Report, fundedAt time.Time) (seconds float64, ok bool) {
	if r.Facts == nil || r.Facts.BlockTime.IsZero() {
		return 0, false
	}
	return r.Facts.BlockTime.Sub(fundedAt).Seconds(), true
}

// Deployer is the account that launched the token, in lower case, or "" when the check did not find it: the sender of
// the creating transaction (for a launchpad token, whoever called the launchpad), else the account whose history
// facts read. One account can launch thousands of near-identical tokens in a day, and those are not independent
// samples.
func Deployer(r *check.Report) string {
	if r.Facts == nil {
		return ""
	}
	if c := r.Facts.Contract.Creation; c != nil && c.Deployer != (common.Address{}) {
		return strings.ToLower(c.Deployer.Hex())
	}
	if d := r.Facts.Deployer; d != nil && d.Address != (common.Address{}) {
		return strings.ToLower(d.Address.Hex())
	}
	return ""
}
