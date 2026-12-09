package store

import (
	"errors"
	"llm-refund/internal/refundprovider"
	"testing"
)

func TestServiceCloseBlocksAdmissionClaimAndHeartbeat(t *testing.T) {
	s, a, u := fixture(t)
	configure(t, s, a, 1)
	j := resourceJob(t, s, u, "switch@fixture.invalid")
	if _, err := s.Pool.Exec(testctx, "UPDATE service_controls SET enabled=false WHERE business='refund'"); err != nil {
		t.Fatal(err)
	}
	if got, err := s.ClaimRefund(testctx); err != nil || got != nil {
		t.Fatalf("closed service claimed a job: %v", err)
	}
	if err := s.RenewRefundLease(testctx, j); !errors.Is(err, ErrState) {
		t.Fatalf("heartbeat should stop: %v", err)
	}
	if err := s.RefundCheckpoint(testctx, j, Checkpoint{Method: "inviting"}); !errors.Is(err, ErrState) {
		t.Fatalf("upstream mutation checkpoint allowed: %v", err)
	}
	_, _, err := s.CreateRefunds(testctx, u, "closed-admission", []refundprovider.Account{{Email: "new@fixture.invalid", Password: "fixture", TOTPSecret: "JBSWY3DPEHPK3PXP"}}, 100)
	if !errors.Is(err, ErrSubmissionPaused) {
		t.Fatalf("admission was allowed: %v", err)
	}
}
