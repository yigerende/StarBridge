package main

import (
	"context"
	"llm-refund/internal/refundworker"
	"llm-refund/internal/store"
	"time"
)

type serviceRunner struct {
	refundworker.ProtocolRunner
	db *store.Store
}

func (r serviceRunner) Run(ctx context.Context, j *store.RefundJob, checkpoint func(store.Checkpoint) error) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan struct{})
	defer close(done)
	go func() {
		timer := time.NewTicker(time.Second)
		defer timer.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-done:
				return
			case <-timer.C:
				if !r.db.RefundServiceOpen(ctx) {
					cancel()
					return
				}
			}
		}
	}()
	return r.ProtocolRunner.Run(ctx, j, checkpoint)
}
