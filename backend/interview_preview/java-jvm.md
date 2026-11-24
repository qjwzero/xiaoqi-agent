# Java 面试笔记 · JVM

## JVM 堆与虚拟机栈

JVM 堆由线程共享，是 Java 对象实例和数组的逻辑存储区域。虚拟机栈是线程私有的，每次调用 Java 方法都会创建栈帧，栈帧包含局部变量表、操作数栈等数据，方法结束后出栈。局部变量可以保存对象引用，引用与它指向的对象是不同的数据。

## StackOverflowError 与 OutOfMemoryError

当线程需要的虚拟机栈深度超过上限时会抛出 StackOverflowError，缺少终止条件的递归是常见原因。堆中的对象分配失败，且垃圾回收或堆扩展也无法提供足够空间时，可能抛出 OutOfMemoryError。OutOfMemoryError 也可能发生在堆以外的内存区域。

## GC Roots 与可达性分析

JVM 垃圾回收会从 GC Roots 出发沿引用关系追踪对象，例如活动栈帧中的对象引用。多个对象即使彼此循环引用，只要从 GC Roots 无法到达，也可以成为回收候选。对象成为回收候选后，实际回收时点由收集器决定。
