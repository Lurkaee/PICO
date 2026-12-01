import { useEffect, useRef, useState, useCallback } from 'react';

interface ScrollRevealOptions {
  threshold?: number | number[];
  rootMargin?: string;
  triggerOnce?: boolean;
  root?: Element | null;
}

interface ScrollRevealReturn {
  ref: (node: HTMLElement | null) => void;
  isVisible: boolean;
  entry: IntersectionObserverEntry | null;
}

/**
 * Scroll reveal hook using IntersectionObserver
 * Provides enter/exit animations based on viewport visibility
 */
export function useScrollReveal({
  threshold = 0.1,
  rootMargin = '0px',
  triggerOnce = true,
  root = null,
}: ScrollRevealOptions = {}): ScrollRevealReturn {
  const ref = useRef<HTMLElement | null>(null);
  const [isVisible, setIsVisible] = useState(false);
  const [entry, setEntry] = useState<IntersectionObserverEntry | null>(null);
  const observerRef = useRef<IntersectionObserver | null>(null);

  const setRef = useCallback(
    (node: HTMLElement | null) => {
      if (observerRef.current) {
        observerRef.current.disconnect();
      }
      ref.current = node;
      if (node) {
        const observer = new IntersectionObserver(
          (entries) => {
            entries.forEach((entry) => {
              setEntry(entry);
              if (entry.isIntersecting) {
                setIsVisible(true);
                if (triggerOnce) {
                  observerRef.current?.unobserve(entry.target);
                }
              } else {
                setIsVisible(false);
              }
            });
          },
          { threshold, rootMargin, root }
        );
        observerRef.current = observer;
        observer.observe(node);
      }
    },
    [threshold, rootMargin, triggerOnce, root]
  );

  useEffect(() => {
    return () => {
      observerRef.current?.disconnect();
    };
  }, []);

  return { ref: setRef, isVisible, entry };
}

interface StaggeredRevealOptions extends ScrollRevealOptions {
  staggerDelay?: number;
  maxChildren?: number;
}

/**
 * Hook for staggered children reveal
 * Returns ref for container and visibility states for children
 */
export function useStaggeredReveal(
  options: StaggeredRevealOptions = {}
) {
  const { staggerDelay = 50, maxChildren = 10, ...scrollOptions } = options;
  const containerRef = useRef<HTMLElement | null>(null);
  const [childrenVisible, setChildrenVisible] = useState<Map<number, boolean>>(new Map());

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            // Get all children
            const children = Array.from(entry.target.children);
            children.forEach((_, index) => {
              if (index < maxChildren) {
                setTimeout(() => {
                  setChildrenVisible((prev) => new Map(prev).set(index, true));
                }, index * staggerDelay);
              }
            });
          }
        });
      },
      { threshold: 0.1, rootMargin: '0px', ...scrollOptions }
    );

    observer.observe(container);
    return () => observer.disconnect();
  }, [staggerDelay, maxChildren]);

  return { containerRef, childrenVisible };
}

/**
 * Scroll progress hook - returns scroll progress (0-1) for the document
 */
export function useScrollProgress() {
  const [progress, setProgress] = useState(0);

  useEffect(() => {
    const updateProgress = () => {
      const scrollTop = window.scrollY;
      const docHeight = document.documentElement.scrollHeight - window.innerHeight;
      const progress = docHeight > 0 ? Math.min(scrollTop / docHeight, 1) : 0;
      setProgress(progress);
    };

    updateProgress();
    window.addEventListener('scroll', updateProgress, { passive: true });
    return () => window.removeEventListener('scroll', updateProgress);
  }, []);

  return progress;
}

/**
 * Element scroll progress within its container
 */
export function useElementScrollProgress(
  elementRef: React.RefObject<HTMLElement | null>,
  containerRef?: React.RefObject<HTMLElement | null>
) {
  const [progress, setProgress] = useState(0);

  useEffect(() => {
    const element = elementRef.current;
    const container = containerRef?.current ?? window;
    if (!element) return;

    const updateProgress = () => {
      let progress = 0;
      if (container === window) {
        const scrollTop = window.scrollY;
        const docHeight = document.documentElement.scrollHeight - window.innerHeight;
        if (docHeight > 0) {
          progress = Math.min(scrollTop / docHeight, 1);
        }
      } else if (container instanceof HTMLElement) {
        const containerScrollTop = container.scrollTop;
        const containerScrollHeight = container.scrollHeight - container.clientHeight;
        if (containerScrollHeight > 0) {
          progress = Math.min(containerScrollTop / containerScrollHeight, 1);
        }
      }
      setProgress(progress);
    };

    const containerEl = containerRef?.current ?? window;
    containerEl.addEventListener('scroll', updateProgress, { passive: true });
    updateProgress();

    return () => {
      containerEl.removeEventListener('scroll', updateProgress);
    };
  }, [elementRef, containerRef]);

  return progress;
}