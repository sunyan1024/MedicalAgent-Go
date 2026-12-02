package main

import (
	"context"
	"sync"

	"GoAI/common/rag"

	"github.com/cloudwego/eino/callbacks"
	"github.com/cloudwego/eino/components/embedding"
	"github.com/cloudwego/eino/components/model"
	callbackutils "github.com/cloudwego/eino/utils/callbacks"
)

type modelCall struct {
	Stage string `json:"stage"`
	Usage any    `json:"usage"`
	Error string `json:"error,omitempty"`
}

type traceKey struct{}

type callTrace struct {
	sync.Mutex
	calls []modelCall
}

func (t *callTrace) add(call modelCall) {
	t.Lock()
	defer t.Unlock()
	t.calls = append(t.calls, call)
}

func (t *callTrace) snapshot() []modelCall {
	t.Lock()
	defer t.Unlock()
	return append([]modelCall(nil), t.calls...)
}

func withTrace(ctx context.Context, trace *callTrace) context.Context {
	ctx = context.WithValue(ctx, traceKey{}, trace)
	return rag.WithRerankUsageObserver(ctx, func(totalTokens *int, err error) {
		var usage any
		if totalTokens != nil {
			usage = map[string]int{"total_tokens": *totalTokens}
		}
		capture(ctx, "rerank", usage, err)
	})
}

func capture(ctx context.Context, stage string, usage any, err error) context.Context {
	if trace, ok := ctx.Value(traceKey{}).(*callTrace); ok {
		call := modelCall{Stage: stage, Usage: usage}
		if err != nil {
			call.Error = clean(err.Error())
		}
		trace.add(call)
	}
	return ctx
}

func registerTrace() {
	callbacks.AppendGlobalHandlers(callbackutils.NewHandlerHelper().
		ChatModel(&callbackutils.ModelCallbackHandler{
			OnEnd: func(ctx context.Context, _ *callbacks.RunInfo, out *model.CallbackOutput) context.Context {
				var usage any
				if out != nil && out.TokenUsage != nil && (out.TokenUsage.TotalTokens != 0 || out.TokenUsage.PromptTokens != 0 || out.TokenUsage.CompletionTokens != 0) {
					usage = map[string]int{"total_tokens": out.TokenUsage.TotalTokens, "prompt_tokens": out.TokenUsage.PromptTokens, "completion_tokens": out.TokenUsage.CompletionTokens}
				}
				return capture(ctx, "chat", usage, nil)
			},
			OnError: func(ctx context.Context, _ *callbacks.RunInfo, err error) context.Context {
				return capture(ctx, "chat", nil, err)
			},
		}).
		Embedding(&callbackutils.EmbeddingCallbackHandler{
			OnEnd: func(ctx context.Context, _ *callbacks.RunInfo, out *embedding.CallbackOutput) context.Context {
				var usage any
				if out != nil && out.TokenUsage != nil && (out.TokenUsage.TotalTokens != 0 || out.TokenUsage.PromptTokens != 0 || out.TokenUsage.CompletionTokens != 0) {
					usage = map[string]int{"total_tokens": out.TokenUsage.TotalTokens, "prompt_tokens": out.TokenUsage.PromptTokens, "completion_tokens": out.TokenUsage.CompletionTokens}
				}
				return capture(ctx, "embedding", usage, nil)
			},
			OnError: func(ctx context.Context, _ *callbacks.RunInfo, err error) context.Context {
				return capture(ctx, "embedding", nil, err)
			},
		}).Handler())
}
