package features

import (
	"testing"
	"time"

	"github.com/ethereum/go-ethereum/common"

	"github.com/amirradjou/exitcheck/internal/chain"
	"github.com/amirradjou/exitcheck/internal/check"
	"github.com/amirradjou/exitcheck/internal/facts"
)

func TestCheckLagIsTheAgeOfTheStateTheCheckRead(t *testing.T) {
	funded := time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC)
	for _, c := range []struct {
		name  string
		r     check.Report
		want  float64
		found bool
	}{
		{"same block", check.Report{Facts: &facts.Facts{BlockTime: funded}}, 0, true},
		{"hours late", check.Report{Facts: &facts.Facts{BlockTime: funded.Add(9*time.Hour + 30*time.Minute)}}, 34200, true},
		// A node a block behind on "latest" can hand the check a block from just before the funding one.
		{"a block early", check.Report{Facts: &facts.Facts{BlockTime: funded.Add(-2 * time.Second)}}, -2, true},
		// The wall clock is no stand-in: a backfilled check runs days after its block.
		{"no block time", check.Report{Facts: &facts.Facts{CheckedAt: funded.Add(72 * time.Hour)}}, 0, false},
		{"no facts", check.Report{}, 0, false},
	} {
		got, ok := CheckLag(&c.r, funded)
		if got != c.want || ok != c.found {
			t.Errorf("%s: CheckLag = %v, %v; want %v, %v", c.name, got, ok, c.want, c.found)
		}
	}
}

func TestDeployerPrefersTheCreatingTransactionsSender(t *testing.T) {
	sender := common.HexToAddress("0x734F05D357C0B67DF291082DB6E1D9FC763F5FDA")
	history := common.HexToAddress("0x18c4ec54cd446e18b02cb9d4ac3a5515c49d757c")
	for _, c := range []struct {
		name string
		f    *facts.Facts
		want string
	}{
		{"both", &facts.Facts{
			Contract: facts.Contract{Creation: &chain.Creation{Deployer: sender}},
			Deployer: &facts.DeployerHistory{Address: history},
		}, "0x734f05d357c0b67df291082db6e1d9fc763f5fda"},
		// The creation search can find the block without the transaction.
		{"creation without a sender", &facts.Facts{
			Contract: facts.Contract{Creation: &chain.Creation{Block: 1}},
			Deployer: &facts.DeployerHistory{Address: history},
		}, "0x18c4ec54cd446e18b02cb9d4ac3a5515c49d757c"},
		{"neither", &facts.Facts{}, ""},
		{"no facts", nil, ""},
	} {
		if got := Deployer(&check.Report{Facts: c.f}); got != c.want {
			t.Errorf("%s: Deployer = %q, want %q", c.name, got, c.want)
		}
	}
}
