# UI Rendering

Goal: what the screen shows always reflects the latest state the user produced, every state a view can be in renders deliberately, and work per interaction is proportional to the state that changed.

- **Renders recompute only what changed.** Derived values are computed during render and memoized on their inputs when their cost grows with data; props passed to memoized children keep stable identity across renders; state lives in the lowest component that reads it, so a change re-renders only its readers.
- **Derived state is computed, not synchronized.** **When** a value follows from props or other state, compute it during render instead of copying it into state through an effect, which costs an extra render and opens a stale window.
- **Lists render by identity and only what is visible.** Item keys come from data identity rather than position; lists whose length grows with data render only the visible window or paginate.
- **Data loads at the level that knows the set.** **When** each item in a rendered collection would fetch its own data, the component owning the collection fetches the set in one request and passes each item its slice.
- **High-frequency events are rate-limited.** Handlers for events that can fire faster than the frame rate throttle, debounce, or schedule onto animation frames, and defer expensive work off the input path.
- **Layout reads precede layout writes.** Within one frame, read every layout measurement before writing any style, so a loop never forces one synchronous reflow per iteration; animations change only compositor properties such as transform and opacity.
- **Only the latest request writes state.** **When** an asynchronous result arrives, it updates state only if the input that triggered it is still current; superseded requests are cancelled or their results discarded, so a slow early response never overwrites a newer one.
- **Every view state renders deliberately.** Each view renders an explicit output for every state its data source can be in, and a user action already in flight cannot be submitted again.
- **Subscriptions end with their component.** Everything a component starts that outlives one render is released in its cleanup.
