package main

import (
	"context"
	"errors"
	"regexp"
	"sort"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/kubernetes/fake"
	k8stesting "k8s.io/client-go/testing"
)

const (
	imgRD    = "cguaicadmin/remote-desktop-eng:V1.0.9-beta"
	imgTF    = "cguaicadmin/jupyterlab-tensorflow:V1.0"
	imgTorch = "cguaicadmin/newlab-newpytorch:V1.0.9-beta"
	cmName   = "jupyter-web-app-config-x"
)

var (
	testImages     = []string{imgRD, imgTF, imgTorch}
	eligibleNodes  = []string{"aicmaster", "r740-2", "rtxpro6000", "gpunode054", "hs5800-1", "hs5800-3", "hs5800-4"}
	rfc1123Label   = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	longAgo        = time.Now().Add(-48 * time.Hour)
	controlPlaneTa = corev1.Taint{Key: "node-role.kubernetes.io/control-plane", Effect: corev1.TaintEffectNoSchedule}
	restrictedGPU  = corev1.Taint{Key: "restricted-gpu", Value: "advance", Effect: corev1.TaintEffectNoSchedule}
)

// ---------- fixtures ----------

func spawnerYAML(images ...string) string {
	var b strings.Builder
	b.WriteString("spawnerFormDefaults:\n  image:\n    value: " + images[0] + "\n    options:\n")
	for _, i := range images {
		b.WriteString("    - " + i + "\n")
	}
	return b.String()
}

func mkDeployment(cm string) *appsv1.Deployment {
	vols := []corev1.Volume{{Name: "other", VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}}
	if cm != "" {
		vols = append(vols, corev1.Volume{Name: "config-volume", VolumeSource: corev1.VolumeSource{
			ConfigMap: &corev1.ConfigMapVolumeSource{LocalObjectReference: corev1.LocalObjectReference{Name: cm}}}})
	}
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: deploymentName, Namespace: deploymentNS},
		Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{Name: "app", Image: "jwa"}},
			Volumes:    vols,
		}}},
	}
}

func mkConfigMap(name string, images ...string) *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: deploymentNS},
		Data:       map[string]string{"spawner_ui_config.yaml": spawnerYAML(images...)},
	}
}

func mkNode(name string, readyStatus corev1.ConditionStatus, readySince time.Time, unschedulable bool, taints ...corev1.Taint) *corev1.Node {
	return &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{Name: name},
		Spec:       corev1.NodeSpec{Unschedulable: unschedulable, Taints: taints},
		Status: corev1.NodeStatus{Conditions: []corev1.NodeCondition{
			{Type: corev1.NodeMemoryPressure, Status: corev1.ConditionFalse},
			{Type: corev1.NodeReady, Status: readyStatus, LastTransitionTime: metav1.NewTime(readySince)},
		}},
	}
}

func deadNode(name string) *corev1.Node {
	return mkNode(name, corev1.ConditionUnknown, time.Now().Add(-3*time.Hour), true,
		corev1.Taint{Key: "node.kubernetes.io/unschedulable", Effect: corev1.TaintEffectNoSchedule},
		corev1.Taint{Key: "node.kubernetes.io/unreachable", Effect: corev1.TaintEffectNoSchedule},
		corev1.Taint{Key: "node.kubernetes.io/unreachable", Effect: corev1.TaintEffectNoExecute},
		corev1.Taint{Key: "node.cilium.io/agent-not-ready", Effect: corev1.TaintEffectNoSchedule},
	)
}

func realNodes() []runtime.Object {
	return []runtime.Object{
		mkNode("aicmaster", corev1.ConditionTrue, longAgo, false, controlPlaneTa),
		mkNode("r740-2", corev1.ConditionTrue, longAgo, false, controlPlaneTa),
		mkNode("rtxpro6000", corev1.ConditionTrue, longAgo, false, restrictedGPU),
		mkNode("gpunode054", corev1.ConditionTrue, longAgo, false),
		mkNode("hs5800-1", corev1.ConditionTrue, longAgo, false),
		mkNode("hs5800-3", corev1.ConditionTrue, longAgo, false),
		mkNode("hs5800-4", corev1.ConditionTrue, longAgo, false),
		deadNode("hs5800-2"),
	}
}

func newCluster(images []string, extra ...runtime.Object) *fake.Clientset {
	objs := []runtime.Object{mkDeployment(cmName), mkConfigMap(cmName, images...)}
	// other ConfigMaps with the same prefix that the Deployment does NOT reference
	objs = append(objs, mkConfigMap("jupyter-web-app-config-old", "cguaicadmin/should-not-be-used:V0"))
	objs = append(objs, realNodes()...)
	objs = append(objs, extra...)
	return fake.NewSimpleClientset(objs...)
}

// legacy Job as created by the original V1.0.0 (no labels, NodeName set)
func legacyJob(name, image, node string) *batchv1.Job {
	return &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: pullImageNS},
		Spec: batchv1.JobSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			NodeName:      node,
			RestartPolicy: corev1.RestartPolicyNever,
			Containers:    []corev1.Container{{Name: "puller", Image: image, Command: []string{"echo", "image pulled!"}}},
		}}},
	}
}

func managedJob(image, node string) *batchv1.Job {
	j := legacyJob(generateJobName(image, node), image, node)
	j.Spec.Template.Spec.NodeName = ""
	j.Labels = map[string]string{labelManagedBy: managedByValue, labelNode: node}
	j.Annotations = map[string]string{annoImage: image}
	return j
}

// ---------- helpers ----------

func listJobs(t *testing.T, cs *fake.Clientset) map[string]batchv1.Job {
	t.Helper()
	l, err := cs.BatchV1().Jobs(pullImageNS).List(context.Background(), metav1.ListOptions{})
	if err != nil {
		t.Fatal(err)
	}
	out := map[string]batchv1.Job{}
	for _, j := range l.Items {
		out[j.Name] = j
	}
	return out
}

type counts struct {
	creates, deletes int
	deleted          []string
	createdNames     []string
}

func jobActions(cs *fake.Clientset) counts {
	var c counts
	for _, a := range cs.Actions() {
		if a.GetResource().Resource != "jobs" {
			continue
		}
		switch act := a.(type) {
		case k8stesting.CreateAction:
			if act.GetVerb() == "create" {
				c.creates++
				if j, ok := act.GetObject().(*batchv1.Job); ok {
					c.createdNames = append(c.createdNames, j.Name)
				}
			}
		case k8stesting.DeleteAction:
			c.deletes++
			c.deleted = append(c.deleted, act.GetName())
		}
	}
	sort.Strings(c.deleted)
	return c
}

func mustReconcile(t *testing.T, cs *fake.Clientset) {
	t.Helper()
	if _, err := reconcileJobs(cs); err != nil {
		t.Fatalf("reconcileJobs returned error: %v", err)
	}
}

func jobNode(j batchv1.Job) string {
	aff := j.Spec.Template.Spec.Affinity
	if aff == nil || aff.NodeAffinity == nil || aff.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution == nil {
		return ""
	}
	terms := aff.NodeAffinity.RequiredDuringSchedulingIgnoredDuringExecution.NodeSelectorTerms
	if len(terms) != 1 || len(terms[0].MatchFields) != 1 || len(terms[0].MatchExpressions) != 0 {
		return ""
	}
	r := terms[0].MatchFields[0]
	if r.Key != "metadata.name" || r.Operator != corev1.NodeSelectorOpIn || len(r.Values) != 1 {
		return ""
	}
	return r.Values[0]
}

func expectedTolerations(node string) []corev1.Toleration {
	switch node {
	case "aicmaster", "r740-2":
		return []corev1.Toleration{{Key: "node-role.kubernetes.io/control-plane", Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoSchedule}}
	case "rtxpro6000":
		return []corev1.Toleration{{Key: "restricted-gpu", Operator: corev1.TolerationOpEqual, Value: "advance", Effect: corev1.TaintEffectNoSchedule}}
	}
	return nil
}

func tolEqual(a, b []corev1.Toleration) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i].Key != b[i].Key || a[i].Operator != b[i].Operator || a[i].Value != b[i].Value || a[i].Effect != b[i].Effect || a[i].TolerationSeconds != nil {
			return false
		}
	}
	return true
}

// ---------- scenarios ----------

// 1. Fresh cluster
func TestReconcileFreshCluster(t *testing.T) {
	cs := newCluster(testImages)
	mustReconcile(t, cs)

	jobs := listJobs(t, cs)
	if want := len(testImages) * len(eligibleNodes); len(jobs) != want {
		t.Fatalf("want %d jobs, got %d", want, len(jobs))
	}
	if c := jobActions(cs); c.deletes != 0 || c.creates != len(jobs) {
		t.Errorf("fresh cluster: creates=%d deletes=%d", c.creates, c.deletes)
	}

	pairs := map[string]bool{}
	for name, j := range jobs {
		if len(name) > 63 || !rfc1123Label.MatchString(name) {
			t.Errorf("invalid job name %q (len %d)", name, len(name))
		}
		ps := j.Spec.Template.Spec
		if ps.NodeName != "" {
			t.Errorf("%s: PodSpec.NodeName set to %q", name, ps.NodeName)
		}
		node := jobNode(j)
		if node == "" {
			t.Errorf("%s: missing/incorrect required nodeAffinity matchFields metadata.name In [node]", name)
			continue
		}
		if node == "hs5800-2" {
			t.Errorf("%s: job created for dead node hs5800-2", name)
		}
		if j.Labels[labelManagedBy] != managedByValue || j.Labels[labelNode] != node {
			t.Errorf("%s: bad labels %v", name, j.Labels)
		}
		img := j.Annotations[annoImage]
		if len(ps.Containers) != 1 || ps.Containers[0].Image != img {
			t.Errorf("%s: annotation image %q vs container %+v", name, img, ps.Containers)
		}
		if ps.RestartPolicy != corev1.RestartPolicyNever {
			t.Errorf("%s: restartPolicy %q", name, ps.RestartPolicy)
		}
		if j.Spec.ActiveDeadlineSeconds == nil || j.Spec.TTLSecondsAfterFinished == nil || j.Spec.BackoffLimit == nil || *j.Spec.BackoffLimit != 0 {
			t.Errorf("%s: deadline/ttl/backoffLimit not set: %+v", name, j.Spec)
		}
		for _, tol := range ps.Tolerations {
			if strings.HasPrefix(tol.Key, "node.kubernetes.io/") || strings.HasPrefix(tol.Key, "node.cilium.io/") || tol.Key == "" {
				t.Errorf("%s: forbidden toleration %+v", name, tol)
			}
		}
		if !tolEqual(ps.Tolerations, expectedTolerations(node)) {
			t.Errorf("%s: tolerations %+v, want %+v", name, ps.Tolerations, expectedTolerations(node))
		}
		if name != generateJobName(img, node) {
			t.Errorf("%s: name does not match generateJobName(%q,%q)", name, img, node)
		}
		pairs[img+"|"+node] = true
	}
	for _, img := range testImages {
		for _, n := range eligibleNodes {
			if !pairs[img+"|"+n] {
				t.Errorf("missing job for image %s node %s", img, n)
			}
		}
		if pairs[img+"|hs5800-2"] {
			t.Errorf("job for dead node hs5800-2 image %s", img)
		}
	}
	if pairs["cguaicadmin/should-not-be-used:V0|aicmaster"] {
		t.Error("used images from an unreferenced ConfigMap")
	}
}

// 2. Idempotency
func TestReconcileIdempotent(t *testing.T) {
	cs := newCluster(testImages)
	mustReconcile(t, cs)
	before := listJobs(t, cs)
	cs.ClearActions()
	mustReconcile(t, cs)
	c := jobActions(cs)
	if c.creates != 0 || c.deletes != 0 {
		t.Errorf("second reconcile: creates=%d deletes=%d (%v)", c.creates, c.deletes, c.deleted)
	}
	if len(listJobs(t, cs)) != len(before) {
		t.Error("job count changed")
	}
	// and a third time, just to be sure nothing oscillates
	cs.ClearActions()
	mustReconcile(t, cs)
	if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
		t.Errorf("third reconcile: creates=%d deletes=%d", c.creates, c.deletes)
	}
}

// 3. Legacy cleanup
func TestReconcileLegacyJobs(t *testing.T) {
	// An unlabeled (legacy) Job that happens to have a desired name is replaced by a managed one.
	// (Real V1.0.0 names never carry the hash suffix, so this cannot happen in practice.)
	replaceName := generateJobName(imgRD, "hs5800-1")
	replace := legacyJob(replaceName, imgRD, "hs5800-1")
	deadNodeLegacy := legacyJob(generateJobName(imgRD, "hs5800-2"), imgRD, "hs5800-2")
	oldImageLegacy := legacyJob(generateJobName("cguaicadmin/old-image:V0.1", "hs5800-3"), "cguaicadmin/old-image:V0.1", "hs5800-3")
	// legacy truncated invalid-looking name from V1.0.0 (ends with '-'; the fake tracker doesn't validate)
	truncLegacy := legacyJob("job-cguaicadmin-remote-desktop-ros-eng-v1-0-8-hs5800-", "cguaicadmin/remote-desktop-ros-eng:V1.0.8", "hs5800-1")
	// a Job in another namespace must never be touched
	other := legacyJob("unrelated", "busybox", "hs5800-1")
	other.Namespace = "default"

	cs := newCluster(testImages, replace, deadNodeLegacy, oldImageLegacy, truncLegacy, other)
	mustReconcile(t, cs)

	c := jobActions(cs)
	wantDeleted := []string{replaceName, deadNodeLegacy.Name, oldImageLegacy.Name, truncLegacy.Name}
	sort.Strings(wantDeleted)
	if strings.Join(c.deleted, ",") != strings.Join(wantDeleted, ",") {
		t.Errorf("deleted %v, want %v", c.deleted, wantDeleted)
	}
	jobs := listJobs(t, cs)
	if j, ok := jobs[replaceName]; !ok {
		t.Errorf("job %s was not recreated", replaceName)
	} else if j.Labels[labelManagedBy] != managedByValue {
		t.Errorf("job %s should have been replaced by a managed Job", replaceName)
	}
	if want := len(testImages) * len(eligibleNodes); c.creates != want {
		t.Errorf("creates=%d, want %d", c.creates, want)
	}
	if len(jobs) != len(testImages)*len(eligibleNodes) {
		t.Errorf("jobs=%d, want %d", len(jobs), len(testImages)*len(eligibleNodes))
	}
	if _, err := cs.BatchV1().Jobs("default").Get(context.Background(), "unrelated", metav1.GetOptions{}); err != nil {
		t.Errorf("job in other namespace touched: %v", err)
	}
	// Background propagation (so pods get GC'd)
	for _, a := range cs.Actions() {
		if d, ok := a.(k8stesting.DeleteAction); ok && d.GetResource().Resource == "jobs" {
			pp := d.GetDeleteOptions().PropagationPolicy
			if pp == nil || *pp != metav1.DeletePropagationBackground {
				t.Errorf("delete %s without Background propagation", d.GetName())
			}
		}
	}
	// second pass is a no-op
	cs.ClearActions()
	mustReconcile(t, cs)
	if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
		t.Errorf("after legacy cleanup second reconcile: creates=%d deletes=%d", c.creates, c.deletes)
	}
}

// 4. Image removed from ConfigMap
func TestReconcileImageRemoved(t *testing.T) {
	cs := newCluster(testImages)
	mustReconcile(t, cs)

	cm := mkConfigMap(cmName, imgRD, imgTorch) // imgTF removed
	if _, err := cs.CoreV1().ConfigMaps(deploymentNS).Update(context.Background(), cm, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	c := jobActions(cs)
	if c.creates != 0 {
		t.Errorf("creates=%d, want 0", c.creates)
	}
	if c.deletes != len(eligibleNodes) {
		t.Errorf("deletes=%d, want %d", c.deletes, len(eligibleNodes))
	}
	for _, n := range c.deleted {
		if !strings.Contains(n, "jupyterlab-tensorflow") {
			t.Errorf("deleted job %s which is not for the removed image", n)
		}
	}
	for _, j := range listJobs(t, cs) {
		if j.Annotations[annoImage] == imgTF {
			t.Errorf("job %s for removed image still present", j.Name)
		}
	}
}

// 4b. Deployment switched to a different ConfigMap (e.g. rollout undo)
func TestReconcileDeploymentSwitchesConfigMap(t *testing.T) {
	cs := newCluster(testImages, mkConfigMap("jupyter-web-app-config-y", imgRD))
	mustReconcile(t, cs)
	if _, err := cs.AppsV1().Deployments(deploymentNS).Update(context.Background(), mkDeployment("jupyter-web-app-config-y"), metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	c := jobActions(cs)
	if c.creates != 0 || c.deletes != 2*len(eligibleNodes) {
		t.Errorf("creates=%d deletes=%d, want 0/%d", c.creates, c.deletes, 2*len(eligibleNodes))
	}
}

// 5a. Node deleted
func TestReconcileNodeDeleted(t *testing.T) {
	cs := newCluster(testImages)
	mustReconcile(t, cs)
	if err := cs.CoreV1().Nodes().Delete(context.Background(), "hs5800-4", metav1.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	c := jobActions(cs)
	if c.creates != 0 || c.deletes != len(testImages) {
		t.Errorf("creates=%d deletes=%d, want 0/%d", c.creates, c.deletes, len(testImages))
	}
	for _, j := range listJobs(t, cs) {
		if j.Labels[labelNode] == "hs5800-4" {
			t.Errorf("job %s for deleted node remains", j.Name)
		}
	}
}

// 5b. Node cordoned / NotReady: keep existing, create nothing new
func TestReconcileNodeCordonedOrNotReady(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(n *corev1.Node)
	}{
		{"cordoned", func(n *corev1.Node) { n.Spec.Unschedulable = true }},
		{"notready", func(n *corev1.Node) {
			n.Status.Conditions[1].Status = corev1.ConditionFalse
			n.Status.Conditions[1].LastTransitionTime = metav1.Now()
		}},
		{"unreachable-like-hs5800-2", func(n *corev1.Node) { *n = *deadNode(n.Name) }},
		{"cilium-not-ready", func(n *corev1.Node) {
			n.Spec.Taints = append(n.Spec.Taints, corev1.Taint{Key: "node.cilium.io/agent-not-ready", Effect: corev1.TaintEffectNoSchedule})
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cs := newCluster(testImages)
			mustReconcile(t, cs)
			// TTL controller removed one of hs5800-3's jobs meanwhile
			ttlGone := generateJobName(imgRD, "hs5800-3")
			if err := cs.BatchV1().Jobs(pullImageNS).Delete(context.Background(), ttlGone, metav1.DeleteOptions{}); err != nil {
				t.Fatal(err)
			}
			n, err := cs.CoreV1().Nodes().Get(context.Background(), "hs5800-3", metav1.GetOptions{})
			if err != nil {
				t.Fatal(err)
			}
			tc.mutate(n)
			if _, err := cs.CoreV1().Nodes().Update(context.Background(), n, metav1.UpdateOptions{}); err != nil {
				t.Fatal(err)
			}
			cs.ClearActions()
			mustReconcile(t, cs)
			c := jobActions(cs)
			if c.creates != 0 || c.deletes != 0 {
				t.Errorf("creates=%d (%v) deletes=%d (%v), want 0/0", c.creates, c.createdNames, c.deletes, c.deleted)
			}
			remaining := 0
			for _, j := range listJobs(t, cs) {
				if j.Labels[labelNode] == "hs5800-3" {
					remaining++
				}
			}
			if remaining != len(testImages)-1 {
				t.Errorf("hs5800-3 jobs remaining=%d, want %d", remaining, len(testImages)-1)
			}
		})
	}
}

// 6. Node Ready only 10s ago
func TestReconcileNodeRecentlyReady(t *testing.T) {
	fresh := mkNode("newnode", corev1.ConditionTrue, time.Now().Add(-10*time.Second), false)
	cs := newCluster(testImages, fresh)
	mustReconcile(t, cs)
	for _, j := range listJobs(t, cs) {
		if j.Labels[labelNode] == "newnode" {
			t.Errorf("job %s created for node ready only 10s", j.Name)
		}
	}
	// once stable (simulate 2 min later) the jobs appear
	fresh.Status.Conditions[1].LastTransitionTime = metav1.NewTime(time.Now().Add(-2 * time.Minute))
	if _, err := cs.CoreV1().Nodes().Update(context.Background(), fresh, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	if c := jobActions(cs); c.creates != len(testImages) || c.deletes != 0 {
		t.Errorf("after stabilisation creates=%d deletes=%d, want %d/0", c.creates, c.deletes, len(testImages))
	}
}

// 7. Custom taint maintenance=true:NoExecute on a Ready node
func TestReconcileCustomTaintNotTolerated(t *testing.T) {
	maint := mkNode("maint1", corev1.ConditionTrue, longAgo, false,
		corev1.Taint{Key: "maintenance", Value: "true", Effect: corev1.TaintEffectNoExecute})
	cs := newCluster(testImages, maint)
	mustReconcile(t, cs)
	n := 0
	for _, j := range listJobs(t, cs) {
		if j.Labels[labelNode] != "maint1" {
			continue
		}
		n++
		for _, tol := range j.Spec.Template.Spec.Tolerations {
			if tol.Key == "maintenance" || (tol.Key == "" && tol.Operator == corev1.TolerationOpExists) {
				t.Errorf("job %s tolerates maintenance taint: %+v", j.Name, tol)
			}
		}
	}
	// A node with a NoSchedule/NoExecute taint that is not allowlisted is not eligible:
	// no Jobs are created (their pods could never schedule).
	if n != 0 {
		t.Errorf("expected no jobs for node with untolerated maintenance taint, got %d", n)
	}
}

// 8. API error injection
func TestReconcileErrors(t *testing.T) {
	boom := errors.New("boom")

	t.Run("create-error", func(t *testing.T) {
		cs := newCluster(testImages)
		calls := 0
		cs.PrependReactor("create", "jobs", func(a k8stesting.Action) (bool, runtime.Object, error) {
			calls++
			if calls == 1 {
				return true, nil, boom
			}
			return false, nil, nil
		})
		if _, err := reconcileJobs(cs); err == nil {
			t.Error("want error when job create fails")
		}
		// other jobs still created (one failure doesn't abort the loop)
		if got := len(listJobs(t, cs)); got != len(testImages)*len(eligibleNodes)-1 {
			t.Errorf("jobs=%d, want %d", got, len(testImages)*len(eligibleNodes)-1)
		}
		// retry fills the gap
		cs.ClearActions()
		mustReconcile(t, cs)
		if c := jobActions(cs); c.creates != 1 || c.deletes != 0 {
			t.Errorf("retry creates=%d deletes=%d, want 1/0", c.creates, c.deletes)
		}
	})

	t.Run("already-exists-not-error", func(t *testing.T) {
		cs := newCluster(testImages)
		cs.PrependReactor("create", "jobs", func(a k8stesting.Action) (bool, runtime.Object, error) {
			j := a.(k8stesting.CreateAction).GetObject().(*batchv1.Job)
			return true, nil, apierrors.NewAlreadyExists(schema.GroupResource{Group: "batch", Resource: "jobs"}, j.Name)
		})
		requeue, err := reconcileJobs(cs)
		if err != nil {
			t.Errorf("AlreadyExists must not be an error, got %v", err)
		}
		if requeue != minRetryDelay {
			t.Errorf("AlreadyExists must schedule a retry: requeue=%s, want %s", requeue, minRetryDelay)
		}
	})

	for _, tc := range []struct{ verb, res string }{
		{"list", "nodes"}, {"list", "jobs"}, {"get", "deployments"}, {"get", "configmaps"},
	} {
		t.Run(tc.verb+"-"+tc.res+"-error", func(t *testing.T) {
			cs := newCluster(testImages)
			cs.PrependReactor(tc.verb, tc.res, func(a k8stesting.Action) (bool, runtime.Object, error) {
				return true, nil, boom
			})
			if _, err := reconcileJobs(cs); err == nil {
				t.Errorf("want error when %s %s fails", tc.verb, tc.res)
			}
			if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
				t.Errorf("acted despite error: creates=%d deletes=%d", c.creates, c.deletes)
			}
		})
	}

	t.Run("delete-error", func(t *testing.T) {
		stale := legacyJob("job-legacy-stale", "x", "hs5800-2")
		cs := newCluster(testImages, stale)
		cs.PrependReactor("delete", "jobs", func(a k8stesting.Action) (bool, runtime.Object, error) {
			return true, nil, boom
		})
		if _, err := reconcileJobs(cs); err == nil {
			t.Error("want error when delete fails")
		}
		// creation still proceeds
		if got := len(listJobs(t, cs)); got != len(testImages)*len(eligibleNodes)+1 {
			t.Errorf("jobs=%d, want %d", got, len(testImages)*len(eligibleNodes)+1)
		}
	})

	t.Run("delete-notfound-ok", func(t *testing.T) {
		stale := legacyJob("job-legacy-stale", "x", "hs5800-2")
		cs := newCluster(testImages, stale)
		cs.PrependReactor("delete", "jobs", func(a k8stesting.Action) (bool, runtime.Object, error) {
			return true, nil, apierrors.NewNotFound(schema.GroupResource{Group: "batch", Resource: "jobs"}, "x")
		})
		if _, err := reconcileJobs(cs); err != nil {
			t.Errorf("NotFound on delete must not be an error, got %v", err)
		}
	})
}

// 9. Deployment without matching volume / ConfigMap without key / bad yaml
func TestReconcileNoConfig(t *testing.T) {
	t.Run("no-volume", func(t *testing.T) {
		cs := fake.NewSimpleClientset(append([]runtime.Object{mkDeployment(""), mkConfigMap(cmName, testImages...)}, realNodes()...)...)
		if _, err := reconcileJobs(cs); err != nil {
			t.Errorf("want nil, got %v", err)
		}
		if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
			t.Errorf("creates=%d deletes=%d", c.creates, c.deletes)
		}
	})
	t.Run("missing-key", func(t *testing.T) {
		cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: cmName, Namespace: deploymentNS}, Data: map[string]string{"other.yaml": "x"}}
		cs := fake.NewSimpleClientset(append([]runtime.Object{mkDeployment(cmName), cm, legacyJob("job-legacy", "x", "hs5800-2")}, realNodes()...)...)
		if _, err := reconcileJobs(cs); err != nil {
			t.Errorf("want nil, got %v", err)
		}
		if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
			t.Errorf("creates=%d deletes=%d", c.creates, c.deletes)
		}
	})
	t.Run("bad-yaml", func(t *testing.T) {
		cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: cmName, Namespace: deploymentNS}, Data: map[string]string{"spawner_ui_config.yaml": "spawnerFormDefaults: [unclosed"}}
		cs := fake.NewSimpleClientset(append([]runtime.Object{mkDeployment(cmName), cm}, realNodes()...)...)
		if _, err := reconcileJobs(cs); err != nil {
			t.Errorf("want nil, got %v", err)
		}
		if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
			t.Errorf("creates=%d deletes=%d", c.creates, c.deletes)
		}
	})
	t.Run("deployment-missing", func(t *testing.T) {
		cs := fake.NewSimpleClientset(realNodes()...)
		if _, err := reconcileJobs(cs); err == nil {
			t.Error("want error when Deployment is missing (to retry)")
		}
	})
}

// Extra: an empty options list (e.g. an editor wiped the list) deletes every managed Job.
// Documented behaviour check, not necessarily a bug.
func TestReconcileEmptyImageListDeletesAll(t *testing.T) {
	cs := newCluster(testImages)
	mustReconcile(t, cs)
	cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: cmName, Namespace: deploymentNS},
		Data: map[string]string{"spawner_ui_config.yaml": "spawnerFormDefaults:\n  image:\n    options: []\n"}}
	if _, err := cs.CoreV1().ConfigMaps(deploymentNS).Update(context.Background(), cm, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	c := jobActions(cs)
	t.Logf("empty options list: creates=%d deletes=%d", c.creates, c.deletes)
	if c.creates != 0 {
		t.Errorf("creates=%d", c.creates)
	}
}

// Extra: two distinct images whose sanitised names collide (tags differing only by case,
// or ':' vs '-') must each still be pre-pulled.
func TestReconcileImageNameCollision(t *testing.T) {
	a := "cguaicadmin/foo:V1"
	b := "cguaicadmin/foo:v1"
	if generateJobName(a, "hs5800-1") == generateJobName(b, "hs5800-1") {
		t.Fatalf("images differing only in case map to the same Job name %s", generateJobName(a, "hs5800-1"))
	}
	// ':' vs '-' must not collide either
	if generateJobName("cguaicadmin/foo:1.0", "n") == generateJobName("cguaicadmin/foo-1.0", "n") {
		t.Errorf("images differing only in ':' vs '-' map to the same Job name")
	}
	cs := newCluster([]string{a, b})
	mustReconcile(t, cs)
	got := map[string]bool{}
	for _, j := range listJobs(t, cs) {
		if j.Labels[labelNode] == "hs5800-1" {
			got[j.Annotations[annoImage]] = true
		}
	}
	if !got[a] || !got[b] {
		t.Errorf("collision: on hs5800-1 only images %v were scheduled for pull (want both %q and %q)", got, a, b)
	}
}

// Extra: large-scale first rollout sanity — 76 legacy Jobs, reconcile issues bounded API calls.
func TestReconcileFirstRolloutScale(t *testing.T) {
	var extra []runtime.Object
	nodes := append(append([]string{}, eligibleNodes...), "hs5800-2")
	legacyImgs := []string{imgRD, imgTF, imgTorch, "cguaicadmin/a:1", "cguaicadmin/b:2", "cguaicadmin/c:3", "cguaicadmin/d:4", "cguaicadmin/e:5", "cguaicadmin/f:6", "cguaicadmin/g:7"}
	n := 0
	seen := map[string]bool{}
	for _, img := range legacyImgs {
		for _, nd := range nodes {
			if n == 76 {
				break
			}
			// V1.0.0 naming: no hash, part after "job-" truncated at 50 (may end with '-')
			name := strings.ToLower(regexp.MustCompile(`[^a-zA-Z0-9-]`).ReplaceAllString(img+"-"+nd, "-"))
			if len(name) > 50 {
				name = name[:50]
			}
			name = "job-" + name
			if seen[name] {
				continue // V1.0.0 could not create a second Job with a duplicate truncated name either
			}
			seen[name] = true
			extra = append(extra, legacyJob(name, img, nd))
			n++
		}
	}
	cs := newCluster(testImages, extra...)
	mustReconcile(t, cs)
	c := jobActions(cs)
	total := 0
	for _, a := range cs.Actions() {
		_ = a
		total++
	}
	t.Logf("first rollout: legacy=%d creates=%d deletes=%d totalAPI=%d", n, c.creates, c.deletes, total)
	if total > n+len(testImages)*len(eligibleNodes)+10 {
		t.Errorf("too many API calls: %d", total)
	}
	if c.deletes != n {
		t.Errorf("deletes=%d, want all %d legacy jobs", c.deletes, n)
	}
	if want := len(testImages) * len(eligibleNodes); c.creates != want {
		t.Errorf("creates=%d, want %d", c.creates, want)
	}
	jobs := listJobs(t, cs)
	for name, j := range jobs {
		if j.Labels[labelManagedBy] == "" {
			t.Errorf("legacy (unlabeled) job kept: %s", name)
		}
	}
	cs.ClearActions()
	mustReconcile(t, cs)
	if c := jobActions(cs); c.creates != 0 || c.deletes != 0 {
		t.Errorf("second pass creates=%d deletes=%d", c.creates, c.deletes)
	}
}

// ---------- v2.1: requeue / blocked names / failed Jobs / image mismatch ----------

func failedJob(image, node string, failedAt time.Time) *batchv1.Job {
	j := managedJob(image, node)
	j.Status.Conditions = []batchv1.JobCondition{{
		Type: batchv1.JobFailed, Status: corev1.ConditionTrue, LastTransitionTime: metav1.NewTime(failedAt),
	}}
	return j
}

// A node that became Ready recently is skipped, and reconcile asks to be re-run once it is stable.
func TestReconcileRequeueForUnstableNode(t *testing.T) {
	fresh := mkNode("newnode", corev1.ConditionTrue, time.Now().Add(-10*time.Second), false)
	cs := newCluster(testImages, fresh)
	requeue, err := reconcileJobs(cs)
	if err != nil {
		t.Fatal(err)
	}
	if requeue < 40*time.Second || requeue > nodeStableFor+2*time.Second {
		t.Errorf("requeue=%s, want about %s", requeue, nodeStableFor-10*time.Second)
	}
	// kubelet clock ahead of ours: treated as just-ready, waits the full period
	ahead := mkNode("ahead", corev1.ConditionTrue, time.Now().Add(30*time.Second), false)
	cs = newCluster(testImages, ahead)
	if requeue, _ = reconcileJobs(cs); requeue < nodeStableFor {
		t.Errorf("clock-ahead requeue=%s, want >= %s", requeue, nodeStableFor)
	}
	// all nodes stable: no requeue
	cs = newCluster(testImages)
	if requeue, _ = reconcileJobs(cs); requeue != 0 {
		t.Errorf("stable cluster requeue=%s, want 0", requeue)
	}
}

// A Job that is being deleted is not counted as existing, and blocks its name: reconcile requeues.
func TestReconcileDeletingJobBlocksName(t *testing.T) {
	j := managedJob(imgRD, "hs5800-1")
	now := metav1.Now()
	j.DeletionTimestamp = &now
	j.Finalizers = []string{"foregroundDeletion"}
	cs := newCluster(testImages, j)
	requeue, err := reconcileJobs(cs)
	if err != nil {
		t.Fatalf("AlreadyExists must not be an error: %v", err)
	}
	if requeue != minRetryDelay {
		t.Errorf("requeue=%s, want %s", requeue, minRetryDelay)
	}
	// stuck in foreground deletion: re-issued once as a Background delete
	c := jobActions(cs)
	if c.deletes != 1 || c.deleted[0] != j.Name {
		t.Errorf("want one background re-delete of %s, got %v", j.Name, c.deleted)
	}
	for _, a := range cs.Actions() {
		if d, ok := a.(k8stesting.DeleteAction); ok && d.GetResource().Resource == "jobs" {
			if pp := d.GetDeleteOptions().PropagationPolicy; pp == nil || *pp != metav1.DeletePropagationBackground {
				t.Errorf("re-delete without Background propagation")
			}
		}
	}
}

// A Job being deleted without the foregroundDeletion finalizer is left alone (no repeated deletes).
func TestReconcileDeletingJobNoFinalizer(t *testing.T) {
	j := managedJob(imgRD, "hs5800-1")
	now := metav1.Now()
	j.DeletionTimestamp = &now
	j.Finalizers = []string{"example.com/other"}
	cs := newCluster(testImages, j)
	if _, err := reconcileJobs(cs); err != nil {
		t.Fatal(err)
	}
	if c := jobActions(cs); c.deletes != 0 {
		t.Errorf("unexpected deletes %v", c.deleted)
	}
}

// A node that recovered by losing a taint/cordon (Ready unchanged) gets its earlier failed Job replaced.
func TestReconcileFailedJobAfterUncordon(t *testing.T) {
	failed := failedJob(imgTF, "hs5800-3", time.Now().Add(-20*time.Minute))
	cs := newCluster(testImages, failed)
	// without a recorded recovery, the failed job is kept (bad tag case)
	if _, err := reconcileJobs(cs); err != nil {
		t.Fatal(err)
	}
	if c := jobActions(cs); c.deletes != 0 {
		t.Fatalf("failed job deleted without recovery: %v", c.deleted)
	}
	// node informer recorded an uncordon 5 minutes ago
	eligibleSince.Store("hs5800-3", time.Now().Add(-5*time.Minute))
	defer eligibleSince.Delete("hs5800-3")
	cs.ClearActions()
	if _, err := reconcileJobs(cs); err != nil {
		t.Fatal(err)
	}
	c := jobActions(cs)
	if c.deletes != 1 || c.deleted[0] != failed.Name || c.creates != 1 {
		t.Errorf("want failed job replaced after uncordon, got deletes=%v creates=%d", c.deleted, c.creates)
	}
}

// A Job that failed before its node recovered is deleted and recreated;
// a Job that failed while the node was healthy (e.g. bad tag) is left for TTL/periodic resync.
func TestReconcileFailedJobs(t *testing.T) {
	recovered := mkNode("recovered", corev1.ConditionTrue, time.Now().Add(-5*time.Minute), false)
	before := failedJob(imgRD, "recovered", time.Now().Add(-30*time.Minute))
	badTag := failedJob(imgTF, "hs5800-1", time.Now().Add(-1*time.Minute))
	cs := newCluster(testImages, recovered, before, badTag)
	if _, err := reconcileJobs(cs); err != nil {
		t.Fatal(err)
	}
	c := jobActions(cs)
	if strings.Join(c.deleted, ",") != before.Name {
		t.Errorf("deleted %v, want only %s", c.deleted, before.Name)
	}
	recreated := false
	for _, n := range c.createdNames {
		if n == badTag.Name {
			t.Errorf("failed job %s on a healthy node was recreated", n)
		}
		if n == before.Name {
			recreated = true
		}
	}
	if !recreated {
		// the fake tracker deletes synchronously, so the same pass recreates it
		t.Errorf("job %s was not recreated after node recovery", before.Name)
	}
}

// A managed Job whose name is desired but whose annotation names another image is replaced.
func TestReconcileImageMismatchReplaced(t *testing.T) {
	j := managedJob(imgRD, "hs5800-1")
	j.Annotations[annoImage] = "cguaicadmin/something-else:V9"
	cs := newCluster(testImages, j)
	mustReconcile(t, cs)
	jobs := listJobs(t, cs)
	if got := jobs[j.Name].Annotations[annoImage]; got != imgRD {
		t.Errorf("annotation=%q, want %q", got, imgRD)
	}
}
