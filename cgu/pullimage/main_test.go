package main

import (
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	corev1 "k8s.io/api/core/v1"
)

func TestJobNameUniqueAndValid(t *testing.T) {
	images := []string{
		"cguaicadmin/remote-desktop-eng:V1.0.9-beta",
		"cguaicadmin/remote-desktop-ros-eng:V1.0.8",
		"cguaicadmin/newlab-newpytorch:V1.0.9-beta",
		"cguaicadmin/jupyterlab-tensorflow:V1.0",
	}
	nodes := []string{"aicmaster", "gpunode054", "hs5800-1", "hs5800-2", "hs5800-3", "hs5800-4", "r740-2", "rtxpro6000"}
	seen := map[string]string{}
	for _, img := range images {
		for _, n := range nodes {
			name := generateJobName(img, n)
			if len(name) > 63 {
				t.Errorf("name too long (%d): %s", len(name), name)
			}
			if name[len(name)-1] == '-' {
				t.Errorf("name ends with '-': %s", name)
			}
			if prev, ok := seen[name]; ok {
				t.Errorf("collision %s: %s vs %s/%s", name, prev, img, n)
			}
			seen[name] = img + "/" + n
		}
	}
}

func TestTolerations(t *testing.T) {
	node := &corev1.Node{Spec: corev1.NodeSpec{Taints: []corev1.Taint{
		{Key: "node-role.kubernetes.io/control-plane", Effect: corev1.TaintEffectNoSchedule},
		{Key: "restricted-gpu", Value: "advance", Effect: corev1.TaintEffectNoSchedule},
		{Key: "node.kubernetes.io/unschedulable", Effect: corev1.TaintEffectNoSchedule},
		{Key: "node.kubernetes.io/unreachable", Effect: corev1.TaintEffectNoExecute},
		{Key: "node.cilium.io/agent-not-ready", Effect: corev1.TaintEffectNoSchedule},
		{Key: "maintenance", Value: "true", Effect: corev1.TaintEffectNoExecute},
	}}}
	tols := tolerationsFor(node)
	if len(tols) != 2 {
		t.Fatalf("want 2 tolerations, got %d: %+v", len(tols), tols)
	}
	if tols[0].Operator != corev1.TolerationOpExists || tols[1].Operator != corev1.TolerationOpEqual || tols[1].Value != "advance" {
		t.Errorf("bad tolerations: %+v", tols)
	}
}

func TestNodeEligible(t *testing.T) {
	ready := corev1.NodeCondition{Type: corev1.NodeReady, Status: corev1.ConditionTrue}
	unknown := corev1.NodeCondition{Type: corev1.NodeReady, Status: corev1.ConditionUnknown}
	cases := []struct {
		node *corev1.Node
		want bool
	}{
		{&corev1.Node{Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{ready}}}, true},
		{&corev1.Node{Spec: corev1.NodeSpec{Unschedulable: true}, Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{ready}}}, false},
		{&corev1.Node{Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{unknown}}}, false},
		{&corev1.Node{}, false},
	}
	for i, c := range cases {
		if got := nodeEligible(c.node); got != c.want {
			t.Errorf("case %d: got %v want %v", i, got, c.want)
		}
	}
}

func TestNodeEligibleHealthTaint(t *testing.T) {
	ready := corev1.NodeCondition{Type: corev1.NodeReady, Status: corev1.ConditionTrue}
	n := &corev1.Node{
		Spec:   corev1.NodeSpec{Taints: []corev1.Taint{{Key: "node.cilium.io/agent-not-ready", Effect: corev1.TaintEffectNoSchedule}}},
		Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{ready}},
	}
	if nodeEligible(n) {
		t.Error("node with cilium agent-not-ready taint should not be eligible")
	}
	n.Spec.Taints = []corev1.Taint{{Key: "node-role.kubernetes.io/control-plane", Effect: corev1.TaintEffectNoSchedule}}
	if !nodeEligible(n) {
		t.Error("control-plane node should be eligible")
	}
}

func TestNodeStable(t *testing.T) {
	now := time.Now()
	mk := func(ago time.Duration) *corev1.Node {
		return &corev1.Node{Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{{
			Type: corev1.NodeReady, Status: corev1.ConditionTrue, LastTransitionTime: metav1.NewTime(now.Add(-ago)),
		}}}}
	}
	if nodeStable(mk(10*time.Second), now) {
		t.Error("node ready for 10s should not be stable")
	}
	if !nodeStable(mk(2*time.Minute), now) {
		t.Error("node ready for 2m should be stable")
	}
}
