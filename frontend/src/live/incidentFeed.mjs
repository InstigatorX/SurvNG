import { createIncidentPageCache } from "../incidentNavigation.mjs";

// One visible page per Live view. Invalidating cached data does not stop a
// server query, so keep track of outstanding reads even across navigation.
export function createLiveIncidentFeed(loader) {
  const cache = createIncidentPageCache(loader);
  const running = new Map();
  let current = null;

  function load(key) {
    const pending = cache.load(key);
    running.set(key, pending);
    const release = () => running.delete(key);
    pending.then(release, release);
    return pending;
  }

  function watch(key, { previous, next, onPage, onError }) {
    let loading = false;
    let dirty = false;
    let discard = false;

    function refresh(force) {
      if (loading) {
        dirty = true;
        discard ||= force;
      } else {
        read(false);
      }
    }

    async function read(navigation) {
      loading = true;
      dirty = discard = false;
      try {
        // A prefetched page may have been invalidated in the meantime. Wait
        // for that read, then use only a value still in the current cache.
        const prior = running.get(key);
        if (prior) {
          await Promise.allSettled([prior]);
          if (current !== refresh) return;
          dirty = discard = false;
        }
        const page = cache.peek(key) ?? await load(key);
        if (current !== refresh || discard) return;
        onPage(page);
        if (navigation && !dirty) {
          const neighbors = [previous, page.has_more && next].filter(Boolean);
          for (const neighbor of neighbors) {
            if (!running.has(neighbor)) load(neighbor).catch(() => {
              // The cache drops failures so foreground navigation can retry.
            });
          }
          cache.retain([key, ...neighbors]);
        }
      } catch (error) {
        if (current === refresh && !discard) onError(error);
      } finally {
        loading = false;
        // Publish ordinary results even during continuous activity. Explicit
        // corrections suppress the old result. Both need one fresh read.
        if (current === refresh && dirty) read(false);
      }
    }

    current = refresh;
    read(true);
    return () => {
      if (current === refresh) current = null;
    };
  }

  return {
    watch,
    peek: cache.peek,
    clear: cache.clear,
    refresh({ force = false } = {}) {
      cache.clear();
      current?.(force);
    },
  };
}
