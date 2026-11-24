# Java 面试笔记 · 并发

## volatile 与线程安全的计数

volatile 可以保证可见性。对同一个 volatile 变量的写入，happens-before 后续对它的读取。count++ 包含读取、加一和写回，声明为 volatile 后，整个递增操作仍不具备原子性。多线程需要原子递增时，可以使用 AtomicInteger.incrementAndGet()，或者把递增操作放进同一个锁保护的临界区。

## synchronized 与可重入锁

synchronized 使用对象的监视器。一个线程可以重复获取同一个监视器。退出同步代码块时，监视器会自动释放，包括因异常退出的情况。ReentrantLock 还提供可中断获取、尝试获取和可选的公平策略。获取成功后，通常在 finally 中调用 unlock()。

## ThreadPoolExecutor 如何接收任务

ThreadPoolExecutor 收到任务时，线程数小于 corePoolSize 会尝试新建工作线程。达到核心线程数后，先尝试将任务加入队列。队列放不下时，再尝试创建线程直到 maximumPoolSize。仍无法接收时执行拒绝策略。使用无界队列时，达到核心线程数后任务通常持续排队，maximumPoolSize 通常不再用来扩充工作线程。
