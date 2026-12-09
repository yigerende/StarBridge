package store

import (
	"context"
	"github.com/jackc/pgx/v5"
)

func (s *Store) RefundServiceOpen(ctx context.Context) bool {
	var enabled bool
	return s.Pool.QueryRow(ctx, "SELECT enabled FROM service_controls WHERE business='refund'").Scan(&enabled) == nil && enabled
}
func refundAdmission(ctx context.Context, tx pgx.Tx) error {
	var enabled bool
	if err := tx.QueryRow(ctx, "SELECT enabled FROM service_controls WHERE business='refund' FOR SHARE").Scan(&enabled); err != nil {
		return err
	}
	if !enabled {
		return ErrSubmissionPaused
	}
	return nil
}
