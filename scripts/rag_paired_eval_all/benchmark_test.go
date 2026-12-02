package main

import (
	"context"
	"encoding/json"
	"path/filepath"
	"reflect"
	"testing"
	"time"

	"GoAI/common/aihelper"
	"GoAI/service/rageval"
	"github.com/cloudwego/eino/schema"
)

func TestPairedCaseCheckpointsAndEvidence(t *testing.T) {
	out := t.TempDir()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var stages []string
	ex := excerpt{ID: "chunk-1", Source: "fixture.pdf", Content: "逐字匹配的参考原文。"}
	fixture := func(id string) rageval.EvalCaseRequest {
		return rageval.EvalCaseRequest{ID: id, Question: "测试题目", ExpectedAnswer: "参考答案", ExpectedSources: []string{ex.Source}}
	}
	pair := benchmark{
		out: out, audit: &auditWriter{}, judgeTime: time.Second,
		prepare: func(context.Context, []*schema.Message) (*aihelper.RAGWorkflowPrepared, error) {
			stages = append(stages, "prepare")
			return &aihelper.RAGWorkflowPrepared{
				Docs: []*schema.Document{{ID: ex.ID, Content: ex.Content, MetaData: map[string]any{"original_name": ex.Source}}},
			}, nil
		},
		generate: func(_ context.Context, msgs []*schema.Message) (*schema.Message, error) {
			if msgs[0].Content != answerPrompt {
				t.Fatal("generation prompt changed between arms")
			}
			var input struct {
				Question string    `json:"question"`
				Excerpts []excerpt `json:"reference_excerpts"`
			}
			if err := json.Unmarshal([]byte(msgs[1].Content), &input); err != nil || input.Question != fixture("").Question {
				t.Fatalf("unexpected generation input: %+v, %v", input, err)
			}
			if len(input.Excerpts) == 0 {
				stages = append(stages, "ordinary")
				return schema.AssistantMessage("ordinary", nil), nil
			}
			if !reflect.DeepEqual(input.Excerpts, []excerpt{ex}) {
				t.Fatalf("generation received different excerpts: %v", input.Excerpts)
			}
			stages = append(stages, "rag")
			return schema.AssistantMessage("rag", nil), nil
		},
	}
	caseOne := fixture("first")
	pair.review = func(_ context.Context, _ []*schema.Message) (*schema.Message, error) {
		stages = append(stages, "interrupted")
		cancel()
		return nil, ctx.Err()
	}
	if err := pair.runCase(ctx, 0, 2, caseOne); err != context.Canceled {
		t.Fatalf("expected interruption, got %v", err)
	}
	pair.review = func(_ context.Context, msgs []*schema.Message) (*schema.Message, error) {
		if msgs[0].Content == evidencePrompt {
			stages = append(stages, "evidence")
			return schema.AssistantMessage(`{"reference_points":[{"point":"要点一","citations":[{"id":"chunk-1","quote":"逐字匹配"}]}],"answer_claims":[{"claim":"陈述一","status":"supported","citations":[{"id":"chunk-1","quote":"不存在的引文"}]},{"claim":"陈述二","status":"contradicted","citations":[{"id":"chunk-1","quote":"参考原文"}]}]}`, nil), nil
		}
		var input map[string]string
		if err := json.Unmarshal([]byte(msgs[1].Content), &input); err != nil {
			t.Fatal(err)
		}
		stages = append(stages, "blind "+input["answer_a"])
		winner := "B"
		if input["answer_a"] == "rag" {
			winner = "A"
		}
		return schema.AssistantMessage(`{"a":{"correctness":5,"completeness":5},"b":{"correctness":4,"completeness":4},"winner":"`+winner+`","reason":"有效"}`, nil), nil
	}
	cases := []rageval.EvalCaseRequest{caseOne, fixture("second")}
	for range 2 {
		for i, c := range cases {
			if err := pair.runCase(context.Background(), i, 2, c); err != nil {
				t.Fatal(err)
			}
		}
	}
	want := []string{"ordinary", "prepare", "rag", "interrupted", "blind ordinary", "blind rag", "evidence",
		"prepare", "rag", "ordinary", "blind rag", "blind ordinary", "evidence"}
	if !reflect.DeepEqual(stages, want) {
		t.Fatalf("unexpected execution order: %v", stages)
	}
	for _, c := range cases {
		var row result
		if err := readJSON(filepath.Join(out, c.ID+".json"), &row); err != nil {
			t.Fatal(err)
		}
		if row.Outcome != "rag" || row.Retrieval.ExpectedRank != 1 ||
			!row.Evidence.Result.ReferencePoints[0].Citations[0].Valid ||
			row.Evidence.Result.AnswerClaims[0].Citations[0].Valid ||
			!row.Evidence.Result.AnswerClaims[1].Citations[0].Valid {
			t.Fatalf("unexpected checkpoint: %+v", row)
		}
	}
}

func TestMatchIndexesKeepsPreviousEnterpriseScope(t *testing.T) {
	original := indexRecord{OriginalName: "expected", StoredFileID: "id", IndexStatus: "ready", Ready: true, VectorDocs: 3, KeywordDocs: 3}
	prior := []indexRecord{original}
	cases := []rageval.EvalCaseRequest{{ExpectedSources: []string{"expected"}}}
	extra := indexRecord{OriginalName: "new", StoredFileID: "extra", IndexStatus: "ready", Ready: true}
	matched, err := matchIndexes([]indexRecord{extra, original}, prior, cases, true)
	if err != nil || !reflect.DeepEqual(matched, prior) {
		t.Fatalf("matched indexes = %v, error = %v", matched, err)
	}
	extra.StoredFileID = original.StoredFileID
	if _, err := matchIndexes([]indexRecord{extra, original}, prior, cases, true); err == nil {
		t.Fatal("accepted a new alias of a stored file in the allowlist")
	}
	original.VectorDocs++
	if _, err := matchIndexes([]indexRecord{original}, prior, cases, true); err == nil {
		t.Fatal("accepted changed vector index")
	}
}
