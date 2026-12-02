#!/bin/bash
design=$1
sdc=$2
echo $design > compile.log
echo $sdc >> compile.log

sleep 2

echo "compile done" >> compile.log
