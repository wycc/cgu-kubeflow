package main

import (
	"context"
	"fmt"
	"hash/fnv"
	"log"
	"os"
	"strings"
	"sync"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/cache"

	"sigs.k8s.io/yaml"
)

type SpawnerUIConfig struct {
	SpawnerFormDefaults struct {
		Image struct {
			Options []string `json:"options" yaml:"options"`
		} `json:"image" yaml:"image"`
	} `json:"spawnerFormDefaults" yaml:"spawnerFormDefaults"`
}

const (
	labelManagedBy = "app.kubernetes.io/managed-by"
	labelNode      = "pullimage/node"
	annoImage      = "pullimage/image"
	managedByValue = "pullimage"
)

var (
	deploymentName     = "jupyter-web-app-deployment"
	deploymentNS       = "kubeflow"
	configmapNameStart = "jupyter-web-app-config"
	pullImageNS        = "pullimage"

	// 多個事件在這段時間內只做一次 reconcile（例如啟動時每個 node 都會觸發一次 Add）
	debounceDelay = 10 * time.Second
	// 節點恢復可用後，等它穩定一段時間再派 Job，避免時好時壞的節點一直被派工
	nodeStableFor = 60 * time.Second
	// 定期補做一次（reconcile 只補缺的 Job，不會刪除重建，所以很便宜）
	periodicResync = envDuration("PERIODIC_RESYNC", 6*time.Hour)
	// reconcile 失敗時的重試間隔（指數退避，上限 maxRetryDelay）
	minRetryDelay = 30 * time.Second
	maxRetryDelay = 10 * time.Minute

	// 每個節點最後一次「從不可用變成可用」的時間（uncordon、taint 解除、恢復 Ready）。
	// 用來判斷失敗的 Job 是不是在節點恢復之前失敗的。
	eligibleSince sync.Map // node name -> time.Time

	// kubelet 時鐘偏快的節點：記住未來的 Ready 時間，以及本機第一次看到它的時間。
	aheadReady sync.Map // node name -> readySeen

	// 失敗的 Job 第一次隔多久重試，之後每次加倍，上限 maxFailedJobRetry。
	// 節點剛恢復、舊 pod 還佔滿名額（Too many pods）或大映像來不及拉完時，不必等到定期檢查。
	// FAILED_JOB_RETRY 至少 1 分鐘，避免設成 0 時不斷重建。
	minFailedJobRetry = max(envDuration("FAILED_JOB_RETRY", 10*time.Minute), time.Minute)
	maxFailedJobRetry = 2 * time.Hour
	// Job 結束多久後由 TTL 刪除
	finishedJobTTL = 10 * time.Minute

	// 每個 Job 名稱（映像＋節點）最近的結果。只放在記憶體，重啟後最多多跑一輪已存在的映像。
	results   = map[string]*pullResult{}
	resultsMu sync.Mutex

	// 最近一次定期檢查的時間（受 resultsMu 保護）。在這之前的成功都要重新確認一次；
	// 逐項比較，所以當時不可用的節點之後會補上，也不會因為某個 Job 一直出錯而讓其他映像重跑。
	recheckAt time.Time

	// 這些前綴的 taint 代表節點不健康或被 cordon：不容忍，且視為「不可用」
	healthTaintPrefixes = []string{"node.kubernetes.io/", "node.cilium.io/"}
	// 只容忍這些 key 的 taint（可用環境變數 TOLERATE_TAINT_KEYS 以逗號覆寫）；
	// 不在清單內的自訂 taint（例如管理員用來隔離節點的 taint）不會被容忍
	tolerateTaintKeys = envList("TOLERATE_TAINT_KEYS",
		"node-role.kubernetes.io/control-plane,node-role.kubernetes.io/master,restricted-gpu")
)

func envDuration(key string, def time.Duration) time.Duration {
	if v := os.Getenv(key); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			return d
		}
		log.Printf("環境變數 %s=%q 格式錯誤，使用預設值 %s", key, v, def)
	}
	return def
}

func envList(key, def string) []string {
	v := os.Getenv(key)
	if v == "" {
		v = def
	}
	var out []string
	for _, s := range strings.Split(v, ",") {
		if s = strings.TrimSpace(s); s != "" {
			out = append(out, s)
		}
	}
	return out
}

// pullResult：某個（映像, 節點）最近一次的拉取結果。Job 結束 10 分鐘後會被 TTL 刪除，所以要另外記住。
type pullResult struct {
	image, node string
	succeededAt time.Time // 最近一次成功；零值表示沒有成功過
	failedAt    time.Time // 最近一次失敗；成功後清空
	failures    int       // 連續失敗次數
	startedAt   time.Time // 最近一次由本程式建立 Job 的時間（本機時鐘）
	startedUID  types.UID // 該 Job 的 UID
	finishedUID types.UID // 最近一個已記下結果的 Job 的 UID，同一個 Job 只記一次
}

// recordResult：記下已結束的 Job 的結果；執行中或不是本程式建立的 Job 不處理。回傳是否為新的失敗。
func recordResult(job *batchv1.Job) (newFailure bool) {
	if job.Labels[labelManagedBy] != managedByValue {
		return false
	}
	doneAt, failedAt := jobConditionTime(job, batchv1.JobComplete), jobFailedAt(job)
	if doneAt.IsZero() && failedAt.IsZero() {
		return false
	}
	resultsMu.Lock()
	defer resultsMu.Unlock()
	image, node := job.Annotations[annoImage], job.Labels[labelNode]
	res := results[job.Name]
	if res == nil || res.image != image || res.node != node {
		res = &pullResult{image: image, node: node}
		results[job.Name] = res
	}
	// 同一個 Job 會從 informer 與 reconcile 各看到幾次，只記第一次：
	// 下面會把未來的時間改成現在，若每次都重算，失敗會重複計次，成功時間也會一直往後移。
	if job.UID != "" {
		if job.UID == res.finishedUID {
			return false
		}
		res.finishedUID = job.UID
	}
	// Job 的時間由 controller-manager 寫入。它的時鐘若比本機慢，剛跑完的 Job 會看起來比節點恢復還早，
	// 造成反覆重建；結束時間不可能早於建立時間，以本機記下的建立時間為下限。
	if job.UID != "" && job.UID == res.startedUID {
		if !doneAt.IsZero() && doneAt.Before(res.startedAt) {
			doneAt = res.startedAt
		}
		if !failedAt.IsZero() && failedAt.Before(res.startedAt) {
			failedAt = res.startedAt
		}
	}
	// 它的時鐘若比本機快，結束時間會在未來，使重試多等，或漏掉之後的節點恢復與定期檢查；以現在為上限。
	now := time.Now()
	if doneAt.After(now) {
		doneAt = now
	}
	if failedAt.After(now) {
		failedAt = now
	}
	if !doneAt.IsZero() {
		if doneAt.After(res.succeededAt) {
			res.succeededAt = doneAt
		}
		if !res.failedAt.After(doneAt) {
			res.failedAt, res.failures = time.Time{}, 0
		}
		return false
	}
	// 不比已知結果新的失敗不計
	if !failedAt.After(res.failedAt) || failedAt.Before(res.succeededAt) {
		return false
	}
	res.failedAt = failedAt
	res.failures++
	return true
}

// recordStart：記下剛建立的 Job，供 recordResult 校正時鐘差。
func recordStart(job *batchv1.Job, image, node string, now time.Time) {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	res := results[job.Name]
	if res == nil || res.image != image || res.node != node {
		res = &pullResult{image: image, node: node}
		results[job.Name] = res
	}
	res.startedAt, res.startedUID = now, job.UID
}

// markRecheck：定期檢查時呼叫，讓先前成功的映像都重新確認一次。
func markRecheck(now time.Time) {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	recheckAt = now
}

// recheckNeeded：上次成功是在最近一次定期檢查之前。
func recheckNeeded(res pullResult) bool {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	return res.succeededAt.Before(recheckAt)
}

// lastResult：回傳某個 Job 名稱的結果複本；映像不同（雜湊撞名）視為沒有紀錄。
func lastResult(jobName, image string) pullResult {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	if res := results[jobName]; res != nil && res.image == image {
		return *res
	}
	return pullResult{}
}

func hasResult(jobName string) bool {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	return results[jobName] != nil
}

// resetFailures：節點在失敗之後才恢復，先前的失敗次數不再算數，
// 否則恢復後第一次失敗（例如舊 pod 還佔滿名額）就會等到 2 小時。
func resetFailures(jobName string, node *corev1.Node, now time.Time) {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	if res := results[jobName]; res != nil && res.failures > 0 && recoveredAt(node, now).After(res.failedAt) {
		res.failures = 0 // 保留 failedAt，同一個舊 Job 才不會再被計一次
	}
}

// forgetResults：映像已不在清單或節點已不存在時清掉紀錄，之後加回來會重新拉。
func forgetResults(imageWanted, nodeExists map[string]bool) {
	resultsMu.Lock()
	defer resultsMu.Unlock()
	for name, res := range results {
		if !imageWanted[res.image] || !nodeExists[res.node] {
			delete(results, name)
		}
	}
}

// failedRetryWait：失敗的（映像, 節點）還要等多久才能重試；0 表示可以立刻重試。
func failedRetryWait(res pullResult, now time.Time) time.Duration {
	if res.failures == 0 {
		return 0
	}
	delay := minFailedJobRetry
	for i := 1; i < res.failures && delay < maxFailedJobRetry; i++ {
		delay *= 2
	}
	if delay > maxFailedJobRetry {
		delay = maxFailedJobRetry
	}
	if wait := res.failedAt.Add(delay).Sub(now); wait > 0 {
		return wait
	}
	return 0
}

// alreadyPulled：已成功拉過，而且節點之後沒有重新恢復過，平常不必再建 Job（定期檢查時才重新確認）。
// 磁碟壓力期間 kubelet 可能清掉映像，這裡刻意不馬上補拉，避免「拉滿、清掉、再拉」的循環。
func alreadyPulled(res pullResult, node *corev1.Node, now time.Time) bool {
	return !res.succeededAt.IsZero() && !recoveredAt(node, now).After(res.succeededAt)
}

// noteNodeUpdate：記錄節點恢復的時間，並回傳是否需要 reconcile（節點從不可用變成可用）。
// 只是資源壓力解除不算「恢復」：失敗的 Job 照退避時間重試。
func noteNodeUpdate(oldNode, node *corev1.Node, now time.Time) bool {
	if !eligibleIgnoringPressure(oldNode) && eligibleIgnoringPressure(node) {
		eligibleSince.Store(node.Name, now)
		recoveredAt(node, now) // Ready 時間若在未來，現在就記下第一次看到的時間
	}
	return !nodeEligible(oldNode) && nodeEligible(node)
}

// noteJobDeleted：處理 Job 的刪除事件，回傳需要 reconcile 的原因；空字串表示不需要。
func noteJobDeleted(job *batchv1.Job) string {
	if !jobFinished(job) {
		return fmt.Sprintf("Job %s 未完成就被刪除", job.Name)
	}
	// 沒有紀錄表示映像或節點已移除、紀錄剛被 forgetResults 清掉，不可再寫回去，否則加回來時不會重新拉。
	if hasResult(job.Name) && recordResult(job) {
		return fmt.Sprintf("Job %s 失敗", job.Name)
	}
	return ""
}

// errorRetryDelay：reconcile 有錯誤時，多久之後再跑一次。
// 某個 Job 一直出錯時，不可拖慢其他只需短暫等待的 Job（例如剛恢復的節點），所以取較短者。
func errorRetryDelay(retryDelay, requeue time.Duration) time.Duration {
	if requeue > 0 && requeue < retryDelay {
		return requeue
	}
	return retryDelay
}

func main() {
	config, err := rest.InClusterConfig()
	if err != nil {
		log.Fatalf("取得叢集設定失敗: %v", err)
	}
	clientset, err := kubernetes.NewForConfig(config)
	if err != nil {
		log.Fatalf("建立 clientset 失敗: %v", err)
	}

	// 所有事件只送出「需要 reconcile」的訊號，由單一 goroutine 合併後執行。
	trigger := make(chan struct{}, 1)
	requestReconcile := func(reason string) {
		select {
		case trigger <- struct{}{}:
			log.Printf("%s，排程 reconcile", reason)
		default:
			// 已經有一個待執行的 reconcile，合併
		}
	}
	// 只保留一個計時器：每次 reconcile 都會重新算出最近一次需要的時間，
	// 若每次都另開計時器，它們會各自重複排程、越積越多。
	var retryTimer *time.Timer
	requestReconcileAfter := func(d time.Duration, reason string) {
		retryTimer = time.AfterFunc(d, func() { requestReconcile(reason) })
	}

	// kubeflow namespace 的 ConfigMap 與 Deployment。resync 設 0：
	// 原本每 5 分鐘 resync 會對每個符合前綴的 ConfigMap 觸發 UpdateFunc，
	// 導致每隔一兩分鐘就刪除並重建全部 Job。
	kfFactory := informers.NewSharedInformerFactoryWithOptions(clientset, 0, informers.WithNamespace(deploymentNS))
	configMapInformer := kfFactory.Core().V1().ConfigMaps().Informer()
	isTarget := func(obj interface{}) (*corev1.ConfigMap, bool) {
		if tomb, ok := obj.(cache.DeletedFinalStateUnknown); ok {
			obj = tomb.Obj
		}
		cm, ok := obj.(*corev1.ConfigMap)
		if !ok {
			return nil, false
		}
		return cm, strings.HasPrefix(cm.Name, configmapNameStart) && cm.Namespace == deploymentNS
	}
	configMapInformer.AddEventHandler(cache.ResourceEventHandlerFuncs{
		AddFunc: func(obj interface{}) {
			if cm, ok := isTarget(obj); ok {
				requestReconcile(fmt.Sprintf("偵測到 ConfigMap %s/%s 新增", cm.Namespace, cm.Name))
			}
		},
		UpdateFunc: func(oldObj, newObj interface{}) {
			oldCM, ok1 := oldObj.(*corev1.ConfigMap)
			cm, ok2 := isTarget(newObj)
			if !ok1 || !ok2 || oldCM.ResourceVersion == cm.ResourceVersion {
				return // resync／relist 且內容沒變，不處理
			}
			requestReconcile(fmt.Sprintf("偵測到 ConfigMap %s/%s 更新", cm.Namespace, cm.Name))
		},
		DeleteFunc: func(obj interface{}) {
			if cm, ok := isTarget(obj); ok {
				requestReconcile(fmt.Sprintf("偵測到 ConfigMap %s/%s 刪除", cm.Namespace, cm.Name))
			}
		},
	})

	// Deployment 改參照另一個 ConfigMap（例如 rollout undo）時也要重新計算映像清單
	deploymentInformer := kfFactory.Apps().V1().Deployments().Informer()
	deploymentInformer.AddEventHandler(cache.ResourceEventHandlerFuncs{
		UpdateFunc: func(oldObj, newObj interface{}) {
			oldDep, ok1 := oldObj.(*appsv1.Deployment)
			dep, ok2 := newObj.(*appsv1.Deployment)
			if !ok1 || !ok2 || dep.Name != deploymentName || oldDep.ResourceVersion == dep.ResourceVersion {
				return
			}
			if spawnerConfigMapName(oldDep) != spawnerConfigMapName(dep) {
				requestReconcile(fmt.Sprintf("偵測到 Deployment %s/%s 改用 ConfigMap %s", dep.Namespace, dep.Name, spawnerConfigMapName(dep)))
			}
		},
	})

	// 監看 node：新節點加入，或節點從「不可用」變成「可用」（uncordon、恢復 Ready、taint 解除）時補拉映像。
	// 剛恢復、還不穩定的節點由 reconcileJobs 回傳等待時間，時間到再補建。
	nodeFactory := informers.NewSharedInformerFactory(clientset, 0)
	nodeInformer := nodeFactory.Core().V1().Nodes().Informer()
	nodeInformer.AddEventHandler(cache.ResourceEventHandlerFuncs{
		AddFunc: func(obj interface{}) {
			if node, ok := obj.(*corev1.Node); ok && nodeEligible(node) {
				requestReconcile(fmt.Sprintf("偵測到 node %s 可用", node.Name))
			}
		},
		UpdateFunc: func(oldObj, newObj interface{}) {
			oldNode, ok1 := oldObj.(*corev1.Node)
			node, ok2 := newObj.(*corev1.Node)
			if ok1 && ok2 && noteNodeUpdate(oldNode, node, time.Now()) {
				requestReconcile(fmt.Sprintf("偵測到 node %s 恢復可用", node.Name))
			}
		},
	})

	// 監看自己建立的 Job：記住結果（TTL 刪除後仍知道成功或失敗），失敗時排程重試
	jobFactory := informers.NewSharedInformerFactoryWithOptions(clientset, 0, informers.WithNamespace(pullImageNS),
		informers.WithTweakListOptions(func(o *metav1.ListOptions) { o.LabelSelector = labelManagedBy + "=" + managedByValue }))
	jobInformer := jobFactory.Batch().V1().Jobs().Informer()
	onJob := func(obj interface{}) {
		if job, ok := obj.(*batchv1.Job); ok && recordResult(job) {
			requestReconcile(fmt.Sprintf("Job %s 失敗", job.Name))
		}
	}
	jobInformer.AddEventHandler(cache.ResourceEventHandlerFuncs{
		AddFunc:    onJob,
		UpdateFunc: func(_, newObj interface{}) { onJob(newObj) },
		// 還沒結束就被刪除（例如有人手動清理）：補建。已結束的由 TTL 刪除，不必處理。
		DeleteFunc: func(obj interface{}) {
			if tomb, ok := obj.(cache.DeletedFinalStateUnknown); ok {
				obj = tomb.Obj
			}
			job, ok := obj.(*batchv1.Job)
			if !ok {
				return
			}
			if reason := noteJobDeleted(job); reason != "" {
				requestReconcile(reason)
			}
		},
	})

	stopCh := make(chan struct{})
	defer close(stopCh)
	kfFactory.Start(stopCh)
	nodeFactory.Start(stopCh)
	jobFactory.Start(stopCh)

	if !cache.WaitForCacheSync(stopCh, configMapInformer.HasSynced, deploymentInformer.HasSynced, nodeInformer.HasSynced, jobInformer.HasSynced) {
		log.Fatalf("cache 同步失敗")
	}

	if periodicResync > 0 {
		go func() {
			for range time.Tick(periodicResync) {
				markRecheck(time.Now())
				requestReconcile("定期檢查")
			}
		}()
	}

	retryDelay := minRetryDelay
	for range trigger {
		time.Sleep(debounceDelay) // 收集這段時間內的其他事件，一起處理
		select {
		case <-trigger:
		default:
		}
		if retryTimer != nil {
			retryTimer.Stop()
		}
		requeue, err := reconcileJobs(clientset)
		if err != nil {
			delay := errorRetryDelay(retryDelay, requeue)
			log.Printf("reconcile 失敗: %v，%s 後重試", err, delay)
			requestReconcileAfter(delay, "重試")
			retryDelay *= 2
			if retryDelay > maxRetryDelay {
				retryDelay = maxRetryDelay
			}
			continue
		}
		retryDelay = minRetryDelay
		if requeue > 0 {
			requestReconcileAfter(requeue, "補建先前無法建立的 Job")
		}
	}
}

func isHealthTaint(key string) bool {
	for _, p := range healthTaintPrefixes {
		if strings.HasPrefix(key, p) {
			return true
		}
	}
	return false
}

// eligibleIgnoringPressure：不看資源壓力（記憶體、磁碟、PID）的 taint 時，節點是否可用。
func eligibleIgnoringPressure(node *corev1.Node) bool {
	n := node.DeepCopy()
	n.Spec.Taints = nil
	for _, t := range node.Spec.Taints {
		switch t.Key {
		case corev1.TaintNodeMemoryPressure, corev1.TaintNodeDiskPressure, corev1.TaintNodePIDPressure:
		default:
			n.Spec.Taints = append(n.Spec.Taints, t)
		}
	}
	return nodeEligible(n)
}

// nodeEligible：節點沒有被 cordon、Ready，而且沒有「不會被容忍」的 NoSchedule／NoExecute taint
// （health 類如 cilium 未就緒、磁碟壓力，或不在 tolerateTaintKeys 內的自訂 taint 如 maintenance）。
// 不會被容忍的節點不派 Job，否則 pod 只會一直 Pending 到 deadline。
func nodeEligible(node *corev1.Node) bool {
	if node.Spec.Unschedulable {
		return false
	}
	for _, t := range node.Spec.Taints {
		if t.Effect != corev1.TaintEffectNoSchedule && t.Effect != corev1.TaintEffectNoExecute {
			continue
		}
		if isHealthTaint(t.Key) || !contains(tolerateTaintKeys, t.Key) {
			return false
		}
	}
	for _, c := range node.Status.Conditions {
		if c.Type == corev1.NodeReady {
			return c.Status == corev1.ConditionTrue
		}
	}
	return false
}

// readySince：Ready condition 最後一次變化的時間（由 kubelet 設定）。
func readySince(node *corev1.Node) time.Time {
	for _, c := range node.Status.Conditions {
		if c.Type == corev1.NodeReady {
			return c.LastTransitionTime.Time
		}
	}
	return time.Time{}
}

// nodeStable：Ready 狀態已持續 nodeStableFor，避免剛恢復又馬上掉線的節點被派工。
func nodeStable(node *corev1.Node, now time.Time) bool {
	return stableWait(node, now) == 0
}

// stableWait：節點恢復可用後還要等多久才算穩定（0 表示已穩定）。
func stableWait(node *corev1.Node, now time.Time) time.Duration {
	if since := now.Sub(recoveredAt(node, now)); since < nodeStableFor {
		return nodeStableFor - since
	}
	return 0
}

// readySeen：某個在未來的 Ready 時間，以及本機第一次看到它的時間。
type readySeen struct{ ready, seen time.Time }

// recoveredAt：節點最近一次恢復可用的時間（Ready 轉換或 eligibleSince 中較晚者）。
// kubelet 時鐘偏快時 Ready 的時間會在未來，不能直接採用（否則會一直被當成剛恢復），
// 改用本機第一次看到它的時間；本機時間追上之後，同一個 Ready 時間仍沿用，才不會再被當成恢復一次。
func recoveredAt(node *corev1.Node, now time.Time) time.Time {
	t := readySince(node)
	if v, ok := aheadReady.Load(node.Name); ok && v.(readySeen).ready.Equal(t) {
		t = v.(readySeen).seen
	} else if t.After(now) {
		aheadReady.Store(node.Name, readySeen{ready: t, seen: now})
		t = now
	}
	if v, ok := eligibleSince.Load(node.Name); ok {
		if e := v.(time.Time); e.After(t) {
			t = e
		}
	}
	return t
}

// jobConditionTime：Job 的某個 condition 成立的時間；不成立回傳零值。
func jobConditionTime(job *batchv1.Job, t batchv1.JobConditionType) time.Time {
	for _, c := range job.Status.Conditions {
		if c.Type == t && c.Status == corev1.ConditionTrue {
			return c.LastTransitionTime.Time
		}
	}
	return time.Time{}
}

// jobFailedAt：Job 失敗（例如超過 activeDeadlineSeconds）的時間；未失敗回傳零值。
func jobFailedAt(job *batchv1.Job) time.Time {
	return jobConditionTime(job, batchv1.JobFailed)
}

// jobFinished：Job 已完成或已失敗。
func jobFinished(job *batchv1.Job) bool {
	return !jobConditionTime(job, batchv1.JobComplete).IsZero() || !jobFailedAt(job).IsZero()
}

// tolerationsFor：只容忍節點上在 tolerateTaintKeys 清單內的 taint（例如 control-plane、restricted-gpu）。
func tolerationsFor(node *corev1.Node) []corev1.Toleration {
	var tolerations []corev1.Toleration
	for _, t := range node.Spec.Taints {
		if isHealthTaint(t.Key) || !contains(tolerateTaintKeys, t.Key) {
			continue
		}
		tol := corev1.Toleration{Key: t.Key, Effect: t.Effect}
		if t.Value == "" {
			tol.Operator = corev1.TolerationOpExists
		} else {
			tol.Operator = corev1.TolerationOpEqual
			tol.Value = t.Value
		}
		tolerations = append(tolerations, tol)
	}
	return tolerations
}

func contains(list []string, s string) bool {
	for _, v := range list {
		if v == s {
			return true
		}
	}
	return false
}

func spawnerConfigMapName(dep *appsv1.Deployment) string {
	for _, vol := range dep.Spec.Template.Spec.Volumes {
		if vol.ConfigMap != nil && strings.HasPrefix(vol.ConfigMap.Name, configmapNameStart) {
			return vol.ConfigMap.Name
		}
	}
	return ""
}

// reconcileJobs：只補缺的 Job，不再每次刪除重建全部 Job。
//   - 每個（映像, 可用且穩定的節點）若沒有對應的 Job 就建立。
//   - 已存在的 Job（執行中、完成）不動，交給 activeDeadlineSeconds／ttlSecondsAfterFinished 收尾；
//     成功的 Job 被 TTL 刪除後，等到定期檢查才會再建立，等於定期重新確認映像存在。
//   - 失敗的 Job 依 failedRetryWait 退避重試（10 分鐘起、每次加倍、上限 2 小時）。
//   - 刪除：映像已不在清單、節點已不存在、舊版留下沒有標籤的 Job、名稱相同但映像不同的 Job，
//     以及節點在「Job 失敗之後」才恢復的失敗 Job（讓它重拉）。
//
// 回傳 requeue > 0 表示有 Job 這次無法建立（節點還不穩定、同名 Job 還在刪除中等），
// 呼叫端應在 requeue 之後再 reconcile 一次，而不是等到定期檢查。
func reconcileJobs(clientset kubernetes.Interface) (requeue time.Duration, err error) {
	ctx := context.Background()
	addRequeue := func(d time.Duration) {
		if d < 5*time.Second {
			d = 5 * time.Second // 避免時鐘誤差造成密集重跑
		}
		if requeue == 0 || d < requeue {
			requeue = d
		}
	}

	dep, err := clientset.AppsV1().Deployments(deploymentNS).Get(ctx, deploymentName, metav1.GetOptions{})
	if err != nil {
		return 0, fmt.Errorf("取得 Deployment %s/%s 失敗: %w", deploymentNS, deploymentName, err)
	}
	volumeName := spawnerConfigMapName(dep)
	if volumeName == "" {
		log.Printf("Deployment %s/%s 並未參照 configmap", deploymentNS, deploymentName)
		return 0, nil
	}

	cm, err := clientset.CoreV1().ConfigMaps(deploymentNS).Get(ctx, volumeName, metav1.GetOptions{})
	if err != nil {
		return 0, fmt.Errorf("取得 ConfigMap %s/%s 失敗: %w", deploymentNS, volumeName, err)
	}
	configContent, ok := cm.Data["spawner_ui_config.yaml"]
	if !ok {
		log.Printf("ConfigMap %s/%s 中找不到 spawner_ui_config.yaml", deploymentNS, volumeName)
		return 0, nil
	}
	var spawnerCfg SpawnerUIConfig
	if err := yaml.Unmarshal([]byte(configContent), &spawnerCfg); err != nil {
		log.Printf("解析 spawner_ui_config.yaml 失敗: %v", err)
		return 0, nil // 設定內容錯誤，重試也沒用，等 ConfigMap 更新
	}
	var images []string
	for _, image := range spawnerCfg.SpawnerFormDefaults.Image.Options {
		if image = strings.TrimSpace(image); image != "" {
			images = append(images, image)
		}
	}

	nodes, err := clientset.CoreV1().Nodes().List(ctx, metav1.ListOptions{})
	if err != nil {
		return 0, fmt.Errorf("取得 node 列表失敗: %w", err)
	}
	jobList, err := clientset.BatchV1().Jobs(pullImageNS).List(ctx, metav1.ListOptions{})
	if err != nil {
		return 0, fmt.Errorf("取得 Job 列表失敗: %w", err)
	}

	// 預期的 Job：名稱 → (映像, 節點)
	type target struct{ image, node string }
	now := time.Now()
	desired := map[string]target{}
	nodeExists := map[string]bool{}
	nodeByName := map[string]*corev1.Node{}
	for i := range nodes.Items {
		node := &nodes.Items[i]
		nodeExists[node.Name] = true
		nodeByName[node.Name] = node
		if !nodeEligible(node) {
			log.Printf("略過 node %s（已 cordon、非 Ready，或有不容忍的 taint）", node.Name)
			continue
		}
		if wait := stableWait(node, now); wait > 0 {
			log.Printf("node %s 剛恢復 Ready，%s 後再補建", node.Name, wait.Round(time.Second))
			addRequeue(wait + time.Second)
			continue
		}
		for _, image := range images {
			desired[generateJobName(image, node.Name)] = target{image, node.Name}
		}
	}
	imageWanted := map[string]bool{}
	for _, image := range images {
		imageWanted[image] = true
	}
	for i := range jobList.Items {
		recordResult(&jobList.Items[i])
	}
	forgetResults(imageWanted, nodeExists)
	for name, t := range desired {
		resetFailures(name, nodeByName[t.node], now)
	}

	// 清除不再需要的 Job
	background := metav1.DeletePropagationBackground
	existing := map[string]bool{}
	var firstErr error
	for i := range jobList.Items {
		job := &jobList.Items[i]
		t, isDesired := desired[job.Name]
		if job.DeletionTimestamp != nil {
			// 刪除中（例如 TTL controller 以 foreground 刪除，而 pod 卡在離線節點）：不算存在。
			// 若是舊版 Job 或擋住預期的名稱，補發一次 background 刪除，讓 Job 物件不必等 pod 就能消失。
			if job.Labels[labelManagedBy] != managedByValue || isDesired {
				if contains(job.Finalizers, metav1.FinalizerDeleteDependents) {
					err := clientset.BatchV1().Jobs(pullImageNS).Delete(ctx, job.Name, metav1.DeleteOptions{PropagationPolicy: &background})
					if err != nil && !apierrors.IsNotFound(err) {
						log.Printf("改以 background 刪除 Job %s 失敗: %v", job.Name, err)
					} else {
						log.Printf("改以 background 刪除卡在 foreground 刪除的 Job %s", job.Name)
					}
				}
			}
			if isDesired {
				addRequeue(minRetryDelay)
			}
			continue
		}
		existing[job.Name] = true
		managed := job.Labels[labelManagedBy] == managedByValue

		var stale bool
		var why string
		switch {
		case !managed:
			stale, why = true, "舊版留下的 Job"
		case isDesired && job.Annotations[annoImage] != t.image:
			stale, why = true, "名稱相同但映像不同"
		case isDesired:
			res := lastResult(job.Name, t.image)
			switch {
			case !jobConditionTime(job, batchv1.JobComplete).IsZero():
				// 拉完之後節點又重新恢復（可能重灌過）：重新確認
				if !alreadyPulled(res, nodeByName[t.node], now) {
					stale, why = true, "節點恢復前完成的 Job"
				} else if recheckNeeded(res) {
					addRequeue(finishedJobTTL) // 定期檢查前剛完成：不刪，等 TTL 刪除後再補做這次檢查
				}
			case !jobFailedAt(job).IsZero():
				// 節點已恢復或退避時間已到就刪掉重拉；否則到時再來
				if wait := failedRetryWait(res, now); wait > 0 {
					addRequeue(wait)
				} else {
					stale, why = true, "重試失敗的 Job"
				}
			}
		default:
			if !imageWanted[job.Annotations[annoImage]] {
				stale, why = true, "映像已不在清單"
			} else if !nodeExists[job.Labels[labelNode]] {
				stale, why = true, "節點已不存在"
			}
			// 其他情況：節點暫時不可用，不刪，交給 deadline／TTL
		}
		if !stale {
			continue
		}
		err := clientset.BatchV1().Jobs(pullImageNS).Delete(ctx, job.Name, metav1.DeleteOptions{PropagationPolicy: &background})
		if err != nil && !apierrors.IsNotFound(err) {
			log.Printf("刪除 Job %s 失敗: %v", job.Name, err)
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		log.Printf("刪除 Job %s（%s）", job.Name, why)
		delete(existing, job.Name)
	}

	// 補建缺少的 Job
	var activeDeadlineSeconds int64 = 900 // 15 分鐘：拉不到（例如 Pending）就讓 Job 失敗
	var backoffLimit int32 = 0            // no retry
	ttlSecondsAfterFinished := int32(finishedJobTTL / time.Second)
	created := 0
	for jobName, t := range desired {
		if existing[jobName] {
			continue
		}
		res := lastResult(jobName, t.image)
		if wait := failedRetryWait(res, now); wait > 0 {
			addRequeue(wait) // 上次失敗的 Job 已被 TTL 刪除，但還沒到重試時間
			continue
		}
		if res.failures == 0 && alreadyPulled(res, nodeByName[t.node], now) && !recheckNeeded(res) {
			continue
		}
		job := &batchv1.Job{
			ObjectMeta: metav1.ObjectMeta{
				Name:        jobName,
				Namespace:   pullImageNS,
				Labels:      map[string]string{labelManagedBy: managedByValue, labelNode: t.node},
				Annotations: map[string]string{annoImage: t.image},
			},
			Spec: batchv1.JobSpec{
				Template: corev1.PodTemplateSpec{
					Spec: corev1.PodSpec{
						// 不寫死 NodeName（會繞過 scheduler，cordon／taint 都擋不住），
						// 改用 nodeAffinity 指定節點，交給 scheduler 判斷。
						Affinity: &corev1.Affinity{
							NodeAffinity: &corev1.NodeAffinity{
								RequiredDuringSchedulingIgnoredDuringExecution: &corev1.NodeSelector{
									NodeSelectorTerms: []corev1.NodeSelectorTerm{{
										MatchFields: []corev1.NodeSelectorRequirement{{
											Key:      "metadata.name",
											Operator: corev1.NodeSelectorOpIn,
											Values:   []string{t.node},
										}},
									}},
								},
							},
						},
						Tolerations:   tolerationsFor(nodeByName[t.node]),
						RestartPolicy: corev1.RestartPolicyNever,
						Containers: []corev1.Container{
							{
								Name:    "puller",
								Image:   t.image,
								Command: []string{"echo", "image pulled!"},
							},
						},
					},
				},
				ActiveDeadlineSeconds:   &activeDeadlineSeconds,
				BackoffLimit:            &backoffLimit,
				TTLSecondsAfterFinished: &ttlSecondsAfterFinished,
			},
		}
		createdJob, err := clientset.BatchV1().Jobs(pullImageNS).Create(ctx, job, metav1.CreateOptions{})
		switch {
		case err == nil:
			created++
			recordStart(createdJob, t.image, t.node, time.Now())
			log.Printf("建立 Job %s (image: %s, node: %s) 成功", jobName, t.image, t.node)
		case apierrors.IsAlreadyExists(err):
			// 同名 Job 還在刪除中，稍後再補
			addRequeue(minRetryDelay)
		default:
			log.Printf("建立 Job %s (image: %s, node: %s) 失敗: %v", jobName, t.image, t.node, err)
			if firstErr == nil {
				firstErr = err
			}
		}
	}
	log.Printf("reconcile 完成：映像 %d 個，預期 Job %d 個，新建 %d 個", len(images), len(desired), created)
	return requeue, firstErr
}

// generateJobName：可讀的前綴（映像＋節點，轉成合法字元並截斷）加上原始字串的雜湊。
// 雜湊用轉換前的原始映像與節點名稱計算，所以 foo:V1 與 foo:v1、或節點名稱被截掉的情況都不會撞名；
// 名稱固定以十六進位數字結尾，一定合法（長度最多 4+41+1+8 = 54）。
func generateJobName(image, nodeName string) string {
	name := strings.ToLower(fmt.Sprintf("%s-%s", image, nodeName))
	name = strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') ||
			(r >= '0' && r <= '9') ||
			r == '-' {
			return r
		}
		return '-'
	}, name)
	if len(name) > 41 {
		name = name[:41]
	}
	h := fnv.New32a()
	h.Write([]byte(image + "\x00" + nodeName))
	return fmt.Sprintf("job-%s-%08x", strings.TrimRight(name, "-"), h.Sum32())
}
