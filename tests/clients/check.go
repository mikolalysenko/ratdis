// Run under check.py against loopback owners.
package main

import (
	"context"
	"fmt"
	"os"
	"time"

	"github.com/redis/go-redis/v9"
)

func exercise(ctx context.Context, c redis.UniversalClient) {
	defer c.Close()
	if err := c.Ping(ctx).Err(); err != nil {
		panic(err)
	}
	keys := []string{"{foo}a", "{bar}b", "{foo}c", "{bar}d"}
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
			c.Get(ctx, key).Err() != redis.Nil {
			panic(key)
		}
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
			exercise(ctx, redis.NewClient(&redis.Options{
				Addr: address, Protocol: protocol, ClientName: "ratdis-go",
			}))
		}
		fmt.Println("go-redis", mode, "RESP", protocol)
	}
}
