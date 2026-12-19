// Run under check.py against loopback owners.
package main

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

func exercise(ctx context.Context, c redis.UniversalClient) {
	defer c.Close()
	if err := c.Ping(ctx).Err(); err != nil {
		panic(err)
	}
	keys := []string{"{foo}a", "{bar}b", "{c}c", "{bar}d"}
	p := c.Pipeline()
	for _, key := range keys {
		p.Set(ctx, key, "value\r\n\x00"+key, time.Minute)
	}
	for _, key := range keys {
		p.Get(ctx, key)
	}
	for _, key := range keys {
		p.Del(ctx, key)
	}
	commands, err := p.Exec(ctx)
	if err != nil {
		panic(err)
	}
	n := len(keys)
	for i, key := range keys {
		if commands[i].(*redis.StatusCmd).Val() != "OK" ||
			commands[i+n].(*redis.StringCmd).Val() != "value\r\n\x00"+key ||
			commands[i+n+n].(*redis.IntCmd).Val() != 1 ||
			c.Get(ctx, key).Err() != redis.Nil ||
			!c.SetNX(ctx, key, key, time.Minute).Val() ||
			c.SetArgs(ctx, key, "ignored", redis.SetArgs{Mode: "NX", Get: true}).Val() != key ||
			c.SetArgs(ctx, key, "other", redis.SetArgs{Mode: "XX", Get: true, KeepTTL: true}).Val() != key ||
			c.PTTL(ctx, key).Val() <= 0 ||
			c.GetDel(ctx, key).Val() != "other" ||
			c.Set(ctx, key, key, 0).Err() != nil ||
			c.StrLen(ctx, key).Val() != int64(len(key)) ||
			c.GetDel(ctx, key).Val() != key ||
			c.GetDel(ctx, key).Err() != redis.Nil {
			panic(key)
		}
	}
}

func discovery(ctx context.Context, c *redis.Client) {
	defer c.Close()
	port, err := strconv.Atoi(os.Args[1])
	if err != nil {
		panic(err)
	}
	rows, err := c.ClusterSlots(ctx).Result()
	if err != nil {
		panic(err)
	}
	if len(rows) != 16384 {
		panic(len(rows))
	}
	for i, row := range rows {
		if row.Start != i || row.End != i || len(row.Nodes) != 1 ||
			row.Nodes[0].Addr != fmt.Sprintf("127.0.0.1:%d", port+i) ||
			row.Nodes[0].ID != fmt.Sprintf("%040x", port+i) {
			panic(i)
		}
	}
	if err := c.Ping(ctx).Err(); err != nil {
		panic(err)
	}
}

func main() {
	address := "127.0.0.1:" + os.Args[1]
	mode := os.Args[2]
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	for _, protocol := range []int{2, 3} {
		if mode == "cluster" {
			exercise(ctx, redis.NewClusterClient(&redis.ClusterOptions{
				Addrs: []string{address}, Protocol: protocol, ClientName: "ratdis-go",
			}))
		} else {
			c := redis.NewClient(&redis.Options{
				Addr: address, Protocol: protocol, ClientName: "ratdis-go",
			})
			if mode == "wide" {
				discovery(ctx, c)
			} else {
				exercise(ctx, c)
			}
		}
		fmt.Println("go-redis", mode, "RESP", protocol)
	}
}
