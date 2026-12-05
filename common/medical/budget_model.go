package medical

import (
	"context"
	"fmt"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
)

// budgetModel supplies live limits on each generation, and disables tools when
// the next model response must summarize. The tool-side checks remain authoritative.
type budgetModel struct {
	base    model.BaseChatModel
	runtime *Runtime
	local   *int
	main    bool
	tools   []*schema.ToolInfo
	refs    *sourceReferences
}

func (m *budgetModel) prepare(msgs []*schema.Message, opts []model.Option) ([]*schema.Message, []model.Option) {
	m.runtime.mu.Lock()
	remaining := max(0, min(3-*m.local, 9-m.runtime.used))
	memoryRemaining := 0
	if m.main && m.runtime.deps.Memory != nil {
		memoryRemaining = max(0, 3-m.runtime.memoryUsed)
	}
	m.runtime.mu.Unlock()
	out := append([]*schema.Message(nil), msgs...)
	instruction := fmt.Sprintf("本Agent当前剩余工具预算：%d 次。已经得到充分结果时立即总结；不要重复调用相同工具和参数。每次模型回复最多调用一个工具。", remaining+memoryRemaining)
	if m.refs != nil && m.refs.needsSearch() && remaining > 0 {
		opts = append(append([]model.Option(nil), opts...), model.WithToolChoice(schema.ToolChoiceForced, "search_medical_knowledge"))
		instruction += " 本次委派尚未检索，必须先调用 search_medical_knowledge。"
	} else if remaining > 0 && m.refs != nil && m.refs.needsWebSearch() {
		opts = append(append([]model.Option(nil), opts...), model.WithToolChoice(schema.ToolChoiceForced, "search_web"))
		instruction += " 用户明确要求联网，本次必须调用 search_web，仅发送必要的医学检索词。"
	}
	if m.main && m.runtime.deps.Memory != nil {
		var available []*schema.ToolInfo
		for _, info := range m.tools {
			if (isMemoryTool(info.Name) && memoryRemaining > 0) || (!isMemoryTool(info.Name) && remaining > 0) {
				available = append(available, info)
			}
		}
		opts = append(append([]model.Option(nil), opts...), model.WithTools(available))
		instruction += fmt.Sprintf(" 医学委派可用 %d 次，记忆工具另有 %d 次；任一类别用完不得再调用该类别。", remaining, memoryRemaining)
	}
	if remaining+memoryRemaining <= 0 {
		instruction = "工具预算已用完，本轮必须根据已有结果输出最终回答；不再调用工具。证据不足就明确列出缺失信息。"
		opts = append(append([]model.Option(nil), opts...), model.WithTools(nil), model.WithToolChoice(schema.ToolChoiceForbidden))
	}
	out = append(out, schema.SystemMessage(instruction))
	return out, opts
}
func (m *budgetModel) Generate(ctx context.Context, msgs []*schema.Message, opts ...model.Option) (*schema.Message, error) {
	msgs, opts = m.prepare(msgs, opts)
	if m.refs == nil {
		return m.base.Generate(ctx, msgs, opts...)
	}
	generateFinal := func(ctx context.Context, messages []*schema.Message) (*schema.Message, error) {
		return m.base.Generate(ctx, messages, model.WithTools(nil), model.WithToolChoice(schema.ToolChoiceForbidden))
	}
	finalizer, structured := m.base.(interface {
		GenerateResearchResult(context.Context, []*schema.Message) (*schema.Message, error)
	})
	if structured {
		generateFinal = finalizer.GenerateResearchResult
	}
	choice := model.GetCommonOptions(nil, opts...).ToolChoice
	var msg *schema.Message
	var err error
	if structured && choice != nil && *choice == schema.ToolChoiceForbidden {
		msg, err = generateFinal(ctx, msgs)
	} else {
		msg, err = m.base.Generate(ctx, msgs, opts...)
		if err != nil || msg == nil || len(msg.ToolCalls) > 0 {
			return msg, err
		}
		if structured {
			// A tool-enabled turn can end early. Format that draft in a
			// separate request so the schema never constrains tool selection.
			msgs = append(msgs, msg, schema.UserMessage("请按约定 JSON 格式提交最终结果，保留已有结论、缺失信息和证据短编号。"))
			msg, err = generateFinal(ctx, msgs)
		}
	}
	if err != nil {
		return nil, err
	}
	if msg == nil || len(msg.ToolCalls) > 0 {
		return nil, fmt.Errorf("医学检索结构化输出缺少最终结果")
	}
	_, formatErr := parseChildResult(msg.Content)
	if formatErr == nil {
		return msg, nil
	}

	// The research AgentTool uses Generate for its final response. Correct it in
	// the same context so the retrieved snippets and their aliases are available.
	msgs = append(msgs, msg, schema.UserMessage(formatErr.Error()+`。请仅修正格式，保留原有结论和来源编号。输出一个合法 JSON 对象，三个字段均为字符串数组，例如 {"findings":[],"evidence":[],"missing":[]}。数组末项后不要加逗号。`))
	corrected, err := generateFinal(ctx, msgs)
	if err != nil {
		return nil, err
	}
	if corrected == nil || len(corrected.ToolCalls) > 0 {
		return nil, fmt.Errorf("子Agent格式修正未返回最终 JSON：%w", formatErr)
	}
	return corrected, nil
}
func (m *budgetModel) Stream(ctx context.Context, msgs []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	msgs, opts = m.prepare(msgs, opts)
	return m.base.Stream(ctx, msgs, opts...)
}
