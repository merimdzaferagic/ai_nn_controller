Background Jobs
===============

Use ``@background_job`` for slow work that would otherwise delay an application's
``process()`` cycle: an external-service request, a database query, model loading,
or training in a library that releases the Python GIL. Each participating app
gets a thread pool owned by the controller. A call submits work and returns a
``Job`` immediately; it does not return the function's result.

Keep quick decisions in ``process()``. For substantial pure-Python CPU work,
use an external worker or service: this pool uses threads, not processes.

Example: Compute Away from the Loop, Apply on the Loop
----------------------------------------------------

This self-contained app computes a rolling mean from a copied measurement
batch. A real job could replace that calculation with a slow service call.
The pending ID prevents submitting duplicate work on every cycle.

.. code-block:: python

   from ai_nn_controller import AicApp, aic_app, background_job

   @aic_app(name="MeanApp")
   class MeanApp(AicApp):
       aic_app_id = 100
       control_loop_update_time = 2
       read_measurements = {3: ["gain"]}
       control_functions = {}
       pending_job_id = None
       mean_gain = None

       @classmethod
       @background_job
       def calculate_mean(cls, samples):
           return sum(samples) / len(samples)

       @classmethod
       def process(cls, measurements):
           if cls.pending_job_id is not None:
               return
           samples = tuple(
               row["gain"] for row in measurements.get(3, [])
               if isinstance(row.get("gain"), (int, float))
           )
           if not samples:
               return
           try:
               job = cls.calculate_mean(samples)
           except RuntimeError as exc:
               cls.obs.log.warning("job_not_submitted", reason=str(exc))
               return
           cls.pending_job_id = job.id

       @classmethod
       def on_job_completed(cls, job):
           if job.id != cls.pending_job_id:
               return
           cls.pending_job_id = None
           if job.state == "succeeded":
               cls.mean_gain = job.result
               cls.obs.log.info("mean_updated", mean_gain=cls.mean_gain)
           else:
               cls.obs.log.warning("mean_failed", reason=job.error)

``@classmethod`` must be above ``@background_job``. The controller must be
initialized and the app started before submission. Incorrect decorator ordering
or a job without ``@classmethod`` is rejected.

Worker methods should receive independent snapshots of data and return results.
Avoid changing shared application state or queuing control commands from the
worker; do that in ``on_job_completed(cls, job)``, which runs on the app's
control-loop thread. Plugins are shared within the controller process, so a
plugin called by a job must support concurrent access or serialize its client.

Completion and Errors
---------------------

``Job`` has ``id``, ``name``, ``state``, ``submitted_at``, ``started_at``,
``finished_at``, ``result``, and ``error`` attributes. States are ``queued``,
``running``, ``succeeded``, ``failed``, and ``cancelled``. Timestamps are Unix
seconds; start/finish timestamps are initially ``None``.

A successful function return is stored in ``job.result``. A worker exception
sets ``state="failed"`` and ``error`` to its exception type and message; the
worker exception itself does not stop the app. Success and failure completions
are delivered once through the optional ``on_job_completed`` hook, after
``process()`` and agent requests and before queued commands are dispatched.
An exception raised by that hook stops the app through the normal stop cleanup.
Keep the hook short.

Background jobs inherit the execution context present at submission and run
inside an observation scope named ``job.<method_name>``. See
:doc:`observability` for contextual logging and operation metrics.

Capacity, Pause, and Stop
------------------------

Each app has two workers and 16 waiting slots. Submitting when capacity is full
raises ``RuntimeError`` immediately. These limits are fixed in the current
implementation. Gate periodic submissions, as above, or catch rejection and
decide on a later control cycle whether to try again.

Pausing suspends the control loop and its completion callbacks; already
submitted workers continue. The runner still accepts direct Python submissions
while paused; integrations should check the app state before submitting. Completion callbacks resume when the app resumes.
Stopping cancels queued jobs, marks outstanding jobs cancelled, and discards
undelivered completions. Python threads already running cannot be forcibly
interrupted: their external side effects can still happen, but late results
are not delivered to the app. Give external clients explicit timeouts.
Cancellation also cannot undo mutations made directly by a worker to class
attributes or other shared objects; applying returned data in the completion
hook keeps those updates under the controller's delivery lifecycle.

Application class attributes are not reset by stopping. If using the pending-ID
pattern above, clear ``MeanApp.pending_job_id`` before restarting a stopped app;
cancelled jobs do not receive a completion callback. Restarting can submit new
jobs, but old worker calls may still occupy pool capacity until they finish.

Inspecting a Job
----------------

The generated ``MeanApp_get_job`` MCP tool accepts ``{"job_id": "<id>"}``.
It is generated only for apps declaring background jobs. Python integrations
can use ``controller.get_job("MeanApp", job_id)``. Queries return a serializable
snapshot, or ``None`` for an unknown or evicted ID. ``job.as_dict()`` also
produces a serializable snapshot; the completion hook receives the raw result.

The runner retains up to 100 terminal jobs once pending completion callbacks
have been drained. Job state and history are process-local and disappear on
process exit. There is no job-list tool or job REST endpoint.
