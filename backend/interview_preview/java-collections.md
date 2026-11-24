# Java 面试笔记 · 集合

## HashMap 的扩容

Java 的 HashMap 默认负载因子为 0.75。在 OpenJDK 8 中，表容量为 16 时，默认扩容阈值为 12。按条目数判断时，插入第 13 个不同的键会触发扩容。扩容通常将表容量加倍，让元素分布到更多桶中，降低碰撞和查找成本。

## HashMap 的键与哈希冲突

HashMap 先根据键的哈希定位桶，再通过键的相等性确定是否命中。重写 equals 时也应重写 hashCode，保证相等的键有相同的哈希值。用作键的字段在入表后发生变化，可能导致原记录无法按新状态查到。

## HashMap 与 ConcurrentHashMap

HashMap 允许一个 null 键，多个键可以映射到 null 值，其并发写入需要调用方同步。ConcurrentHashMap 支持并发读写，禁止 null 键和值。检查后再写入是组合操作，适合用 putIfAbsent、computeIfAbsent 等原子方法完成。
